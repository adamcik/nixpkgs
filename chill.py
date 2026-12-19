"""Publish unchanged upstream commits after seven days of observed channel exposure.

The destination must share Nixpkgs' GitHub fork network. State lives on an independent
branch, never on the mirrored commits. GitHub serializes each ref update; the workflow
serializes complete runs. A partial publication is safe to retry: observations are
persisted before any mirror changes, and mirror updates only fast-forward.
"""

import base64
import collections.abc
import datetime
import json
import os
import pathlib
import re
import typing

import githubkit.exception
import pydantic
import typer

COOLDOWN = datetime.timedelta(days=7)
UPSTREAM = "NixOS/nixpkgs"
STATE_BRANCH = "chilled-state"

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False)


_Timestamp = typing.Annotated[datetime.datetime, pydantic.AwareDatetime]


class Observation(pydantic.BaseModel, extra="forbid", strict=True):
    rev: str
    first_seen: _Timestamp


class Channel(pydantic.BaseModel, extra="forbid", strict=True):
    upstream: str
    observations: list[Observation]


class Journal(pydantic.BaseModel, extra="forbid", strict=True):
    version: typing.Literal[1]
    channels: dict[str, Channel]
    checked_at: _Timestamp


class Publisher(typing.Protocol):
    """Repository operations needed to observe channels and advance mirrors."""

    def require_fork(self, repository: str) -> None:
        """Reject destinations outside the Nixpkgs fork network or without
        chilled-main as the default branch.
        """
        ...

    def ref(self, repository: str, branch: str) -> str | None:
        """Read the current tip SHA without caching. Return None for a missing ref."""
        ...

    def state(self, repository: str, revision: str) -> Journal:
        """Load and validate the journal at the exact chilled-state commit SHA."""
        ...

    def require_ancestor(self, repository: str, older: str, newer: str) -> None:
        """Reject rewinds and divergent histories, allowing identical commits."""
        ...

    def require_publishable(self, revision: str) -> None:
        """Reject upstream commits whose workflow tree lacks explicit approval."""
        ...

    def save_state(self, repository: str, previous: str | None, state: Journal) -> None:
        """Persist observations before any mirror advances.

        Start an independent history when previous is None. Otherwise append to
        that commit and reject a changed journal tip.
        """
        ...

    def publish_mirror(
        self, repository: str, branch: str, revision: str, previous: str | None
    ) -> None:
        """Point the mirror at the exact upstream commit without forcing an update.

        Create the branch when previous is None. Otherwise require the expected
        tip and a fast-forward.
        """
        ...


def synchronize(
    api: Publisher,
    repository: str,
    channels: collections.abc.Mapping[str, str],
    clock: collections.abc.Callable[[], datetime.datetime],
    *,
    dry_run: bool = False,
) -> list[str]:
    """Observe, persist, then promote; never infer age from commit timestamps."""
    now = clock()
    _validate_channels(channels)
    api.require_fork(repository)
    state_head = api.ref(repository, STATE_BRANCH)
    if state_head is None:
        state = Journal(version=1, channels={}, checked_at=now)
    else:
        state = api.state(repository, state_head).model_copy(deep=True)
    if set(state.channels) - set(channels):
        raise ValueError("Removing channels requires an explicit state migration")
    if state.checked_at > now:
        raise ValueError("Clock moved backwards; refusing to publish")

    promotions: list[tuple[str, str, str | None]] = []
    summary: list[str] = []
    for target, upstream in channels.items():
        head = api.ref(UPSTREAM, upstream)
        if head is None:
            raise ValueError(f"Upstream branch disappeared: {upstream}")
        channel = state.channels.setdefault(
            target, Channel(upstream=upstream, observations=[])
        )
        if channel.upstream != upstream:
            raise ValueError(f"Changing {target}'s upstream requires a state migration")
        observations = channel.observations
        if any(item.first_seen > now for item in observations):
            raise ValueError("Observation lies in the future")
        if not observations or observations[-1].rev != head:
            if observations:
                api.require_ancestor(UPSTREAM, observations[-1].rev, head)
            # Timestamp after the read: API latency must not shorten the cooldown.
            first_seen = clock()
            if first_seen < now:
                raise ValueError("Clock moved backwards; refusing to publish")
            observations.append(Observation(rev=head, first_seen=first_seen))

        current = api.ref(repository, target)
        eligible = [item for item in observations if now - item.first_seen >= COOLDOWN]
        candidate = eligible[-1].rev if eligible else None
        if current is not None:
            known = next((item for item in observations if item.rev == current), None)
            if known is None or now - known.first_seen < COOLDOWN:
                raise ValueError(f"Untracked or prematurely published mirror: {target}")
            api.require_ancestor(UPSTREAM, current, head)
        if candidate is not None and candidate != current:
            api.require_ancestor(UPSTREAM, candidate, head)
            if current is not None:
                api.require_ancestor(UPSTREAM, current, candidate)
            api.require_publishable(candidate)
            promotions.append((target, candidate, current))
        summary.append(
            f"{target}: upstream={head}, published={current or 'none'}, "
            f"eligible={candidate or 'warming up'}"
        )
        # Keep the published revision as an anchor, plus all pending observations.
        if current is not None:
            index = next(
                i for i, item in enumerate(observations) if item.rev == current
            )
            channel.observations = observations[index:]

    state.checked_at = now
    if not dry_run:
        api.save_state(repository, state_head, state)
        for branch, revision, previous in promotions:
            api.publish_mirror(repository, branch, revision, previous)
    return summary


class GitHub:
    """Small REST adapter; credentials never enter command arguments or state."""

    def __init__(
        self, client: githubkit.GitHub, approved_workflow_trees: object
    ) -> None:
        if not isinstance(approved_workflow_trees, dict) or any(
            not isinstance(reference, str) or not reference.strip()
            for reference in approved_workflow_trees.values()
        ):
            raise ValueError(
                "Workflow approvals must map tree hashes to a review reference"
            )
        self.client = client
        self.approved_workflow_trees: dict[str, str] = approved_workflow_trees

    def require_fork(self, repository: str) -> None:
        result = self.client.rest.repos.get(*repository.split("/")).json()
        source = result.get("source", {}).get("full_name", "")
        if not result.get("fork") or source.lower() != UPSTREAM.lower():
            raise ValueError("Destination must be in the NixOS/nixpkgs fork network")
        if result["default_branch"] != "chilled-main":
            raise ValueError("Destination's default branch must be chilled-main")

    def require_publishable(self, revision: str) -> None:
        entries = self.client.rest.repos.get_content(
            *UPSTREAM.split("/"), ".github", ref=revision
        ).json()
        if not isinstance(entries, list):
            raise ValueError("Expected an upstream .github directory")
        workflows = next(
            (entry for entry in entries if entry["name"] == "workflows"), None
        )
        if workflows is None or workflows["type"] != "dir":
            raise ValueError("Missing or unexpected upstream workflow directory")
        workflow_tree = workflows["sha"]
        if workflow_tree not in self.approved_workflow_trees:
            raise ValueError(
                f"Unreviewed upstream workflow tree {workflow_tree}; "
                "review its triggers before approving publication"
            )

    def ref(self, repository: str, branch: str) -> str | None:
        try:
            result = self.client.rest.git.get_ref(
                *repository.split("/"), f"heads/{branch}"
            )
        except githubkit.exception.RequestFailed as error:
            if error.response.status_code == 404:
                return None
            raise
        return result.parsed_data.object_.sha

    def state(self, repository: str, revision: str) -> Journal:
        # Read by immutable commit, not a moving branch name.
        result = self.client.rest.repos.get_content(
            *repository.split("/"), "observations.json", ref=revision
        ).json()
        if (
            isinstance(result, list)
            or result["type"] != "file"
            or result["encoding"] != "base64"
        ):
            raise ValueError("Expected a base64-encoded observation journal file")
        return Journal.model_validate_json(base64.b64decode(result["content"]))

    def require_ancestor(self, repository: str, older: str, newer: str) -> None:
        if older == newer:
            return
        result = self.client.rest.repos.compare_commits(
            *repository.split("/"), f"{older}...{newer}"
        ).json()
        if result["status"] not in ("ahead", "identical"):
            raise ValueError(f"Non-fast-forward history: {older} -> {newer}")

    def publish_mirror(
        self, repository: str, branch: str, revision: str, previous: str | None
    ) -> None:
        self.publish(repository, branch, revision, previous)

    def save_state(self, repository: str, previous: str | None, state: Journal) -> None:
        owner, repo = repository.split("/")
        tree = self.client.rest.git.create_tree(
            owner,
            repo,
            data={
                "tree": [
                    {
                        "path": "observations.json",
                        "mode": "100644",
                        "type": "blob",
                        "content": state.model_dump_json(indent=2) + "\n",
                    }
                ]
            },
        )
        commit = self.client.rest.git.create_commit(
            owner,
            repo,
            data={
                "message": (
                    "Record upstream channel observations\n\n"
                    "Persist first-observed times before publishing mirrors so retries "
                    "cannot shorten the seven-day cooldown."
                ),
                "tree": tree.json()["sha"],
                "parents": [previous] if previous else [],
            },
        )
        self.publish(repository, STATE_BRANCH, commit.json()["sha"], previous)

    def publish(
        self, repository: str, branch: str, revision: str, previous: str | None
    ) -> None:
        # Recheck before writing; non-forced PATCH also rejects concurrent rewrites.
        if self.ref(repository, branch) != previous:
            raise ValueError(f"Concurrent update to {branch}; retry the workflow")
        if previous is None:
            self.client.rest.git.create_ref(
                *repository.split("/"),
                data={"ref": f"refs/heads/{branch}", "sha": revision},
            )
        else:
            self.client.rest.git.update_ref(
                *repository.split("/"),
                f"heads/{branch}",
                data={"sha": revision, "force": False},
            )


def _validate_channels(channels: collections.abc.Mapping[str, str]) -> None:
    allowed = {
        "nixos-unstable",
        "nixos-unstable-small",
        "nixos-26.11",
        "nixos-26.11-small",
    }
    if not channels or any(
        upstream not in allowed or target != f"chilled-{upstream}"
        for target, upstream in channels.items()
    ):
        raise ValueError(
            "Only explicitly supported, versioned channel mappings are allowed"
        )


@app.command(help=__doc__)
def main(
    repository: typing.Annotated[
        str, typer.Option("--repository", help="Destination OWNER/REPO")
    ],
    channels: typing.Annotated[
        pathlib.Path,
        typer.Option("--channels", exists=True, dir_okay=False, readable=True),
    ] = pathlib.Path("channels.json"),
    dry_run: typing.Annotated[bool, typer.Option("--dry-run")] = False,
    approved_workflow_trees: typing.Annotated[
        pathlib.Path,
        typer.Option(
            "--approved-workflow-trees", exists=True, dir_okay=False, readable=True
        ),
    ] = pathlib.Path("approved-workflow-trees.json"),
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise typer.BadParameter(
            "Repository must be OWNER/REPO", param_hint="--repository"
        )
    if repository.lower() == UPSTREAM.lower():
        raise typer.BadParameter(
            "Destination must not be upstream Nixpkgs", param_hint="--repository"
        )
    # Ref rechecks must hit GitHub. Retry interrupted writes through the journal.
    with githubkit.GitHub(
        os.environ["GH_TOKEN"], http_cache=False, auto_retry=False, timeout=60
    ) as client:
        api = GitHub(client, json.loads(approved_workflow_trees.read_text()))
        summary = synchronize(
            api,
            repository,
            json.loads(channels.read_text()),
            lambda: datetime.datetime.now(datetime.UTC),
            dry_run=dry_run,
        )
    print("\n".join(summary))


if __name__ == "__main__":
    app()
