from __future__ import annotations

import base64
import collections.abc
import copy
import datetime
import json
import pathlib

import githubkit.exception
import httpx
import pytest
from typer import testing

import chill

_NOW = datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)
_DAY = datetime.timedelta(days=1)
_REPOSITORY = "example/nixpkgs-chilled"
_ALL_CHANNELS = {
    f"chilled-{upstream}": upstream
    for upstream in (
        "nixos-26.11",
        "nixos-26.11-small",
        "nixos-unstable",
        "nixos-unstable-small",
    )
}


@pytest.fixture
def runner() -> testing.CliRunner:
    return testing.CliRunner()


@pytest.fixture
def api() -> MemoryGitHub:
    return MemoryGitHub()


def test_help_needs_no_credentials_or_network(runner: testing.CliRunner) -> None:
    result = runner.invoke(chill.app, ["--help"])
    assert result.exit_code == 0, result.output
    for option in (
        "--repository",
        "--dry-run",
        "--approved-workflow-trees",
    ):
        assert option in result.output


def test_repository_is_required(runner: testing.CliRunner) -> None:
    result = runner.invoke(chill.app, [])
    assert result.exit_code == 2, result.output
    assert "--repository" in result.output


@pytest.mark.parametrize("repository", ["invalid", "owner/repo/extra", "nixos/NIXPKGS"])
def test_invalid_and_upstream_destinations_are_rejected(
    runner: testing.CliRunner, repository: str
) -> None:
    result = runner.invoke(chill.app, ["--repository", repository])
    assert result.exit_code == 2, result.output
    assert "--repository" in result.output


def test_missing_configuration_is_rejected_before_network_access(
    runner: testing.CliRunner, tmp_path: pathlib.Path
) -> None:
    result = runner.invoke(
        chill.app,
        [
            "--repository",
            _REPOSITORY,
            "--approved-workflow-trees",
            str(tmp_path / "missing.json"),
            "--dry-run",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "--approved-workflow-trees" in result.output
    assert "does not exist" in result.output


def test_first_observation_waits_even_when_commit_is_old(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    assert _mirror(api) is None
    assert api.saved is not None
    assert api.saved.channels["chilled-nixos-unstable"].observations == [
        chill.Observation(rev="a", first_seen=_NOW)
    ]


def test_api_latency_does_not_count_toward_seven_full_days(api: MemoryGitHub) -> None:
    latency = datetime.timedelta(seconds=30)
    times = iter((_NOW, _NOW + latency, _NOW + latency))
    chill.synchronize(api, _REPOSITORY, lambda: next(times))
    _run_at(api, _NOW + 7 * _DAY)
    assert _mirror(api) is None
    _run_at(api, _NOW + 7 * _DAY + latency)
    assert _mirror(api) == "a"


def test_seven_day_boundary_and_unchanged_tip(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    _run_at(api, _NOW + 7 * _DAY - datetime.timedelta(seconds=1))
    assert _mirror(api) is None
    _run_at(api, _NOW + 7 * _DAY)
    assert _mirror(api) == "a"
    assert api.events[-3:] == ["save", "publish", "publish"]


def test_publishes_latest_eligible_not_latest_upstream(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    api.heads[chill.UPSTREAM, "nixos-unstable"] = "b"
    _run_at(api, _NOW + _DAY)
    api.heads[chill.UPSTREAM, "nixos-unstable"] = "c"
    _run_at(api, _NOW + 8 * _DAY)
    assert _mirror(api) == "b"
    _run_at(api, _NOW + 15 * _DAY)
    assert _mirror(api) == "c"


def test_duplicate_observations_do_not_restart_cooldown(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    _run_at(api, _NOW + _DAY)
    assert api.saved is not None
    observations = api.saved.channels["chilled-nixos-unstable"].observations
    assert len(observations) == 1
    assert observations[0].first_seen == _NOW


def test_upstream_rewind_is_rejected_without_saving(api: MemoryGitHub) -> None:
    api.heads[chill.UPSTREAM, "nixos-unstable"] = "b"
    _run_at(api, _NOW)
    before = copy.deepcopy(api.saved)
    api.heads[chill.UPSTREAM, "nixos-unstable"] = "a"
    with pytest.raises(ValueError, match="Non-fast-forward"):
        _run_at(api, _NOW + 8 * _DAY)
    assert api.saved == before
    assert _mirror(api) is None


def test_missing_upstream_is_rejected(api: MemoryGitHub) -> None:
    del api.heads[chill.UPSTREAM, "nixos-unstable"]
    with pytest.raises(ValueError, match="disappeared"):
        _run_at(api, _NOW)
    assert api.saved is None


def test_unobserved_existing_mirror_is_rejected(api: MemoryGitHub) -> None:
    api.heads[_REPOSITORY, "chilled-nixos-unstable"] = "a"
    with pytest.raises(ValueError, match="prematurely"):
        _run_at(api, _NOW)
    assert api.saved is None


def test_standalone_destination_is_rejected(api: MemoryGitHub) -> None:
    api.is_fork = False
    with pytest.raises(ValueError, match="fork network"):
        _run_at(api, _NOW)
    assert api.saved is None


@pytest.mark.parametrize("dry_run", [False, True])
def test_unapproved_workflow_blocks_publication_and_dry_run(
    api: MemoryGitHub, dry_run: bool
) -> None:
    _run_at(api, _NOW)
    api.approved = False
    with pytest.raises(ValueError, match="Unreviewed"):
        _run_at(api, _NOW + 7 * _DAY, dry_run=dry_run)
    assert _mirror(api) is None


def test_partial_publication_preserves_age_and_is_retryable(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    api.fail_publication = True
    with pytest.raises(RuntimeError, match="interrupted"):
        _run_at(api, _NOW + 7 * _DAY)
    api.fail_publication = False
    _run_at(api, _NOW + 7 * _DAY)
    assert _mirror(api) == "a"


def test_retry_after_success_does_not_publish_again(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    _run_at(api, _NOW + 7 * _DAY)
    before = api.events.count("publish")
    _run_at(api, _NOW + 7 * _DAY)
    assert api.events.count("publish") == before


def test_retry_after_one_of_four_branches_has_published(api: MemoryGitHub) -> None:
    for upstream in _ALL_CHANNELS.values():
        api.heads[chill.UPSTREAM, upstream] = "a"
    _run_at(api, _NOW)
    api.fail_branch = "chilled-nixos-26.11-small"
    with pytest.raises(RuntimeError, match="interrupted"):
        _run_at(api, _NOW + 7 * _DAY)
    assert api.ref(_REPOSITORY, "chilled-nixos-26.11") == "a"
    assert _mirror(api) is None
    api.fail_branch = None
    _run_at(api, _NOW + 7 * _DAY)
    for target in _ALL_CHANNELS:
        assert api.ref(_REPOSITORY, target) == "a"


def test_same_revision_observed_later_on_another_channel_waits_longer(
    api: MemoryGitHub,
) -> None:
    _run_at(api, _NOW)
    api.heads[chill.UPSTREAM, "nixos-27.05"] = "a"
    _run_at(api, _NOW + _DAY)
    _run_at(api, _NOW + 7 * _DAY)
    assert _mirror(api) == "a"
    assert api.ref(_REPOSITORY, "chilled-nixos-27.05") is None
    _run_at(api, _NOW + 8 * _DAY)
    assert api.ref(_REPOSITORY, "chilled-nixos-27.05") == "a"


def test_dry_run_does_not_save_or_publish(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    before = copy.deepcopy(api.saved)
    _run_at(api, _NOW + 7 * _DAY, dry_run=True)
    assert api.saved == before
    assert _mirror(api) is None


def test_clock_rollback_is_rejected(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    with pytest.raises(ValueError, match="Clock moved backwards"):
        _run_at(api, _NOW - _DAY)


def test_future_observation_is_rejected(api: MemoryGitHub) -> None:
    _run_at(api, _NOW)
    assert api.saved is not None
    api.saved.channels["chilled-nixos-unstable"].observations[0].first_seen = (
        _NOW + 10 * _DAY
    )
    with pytest.raises(ValueError, match="future"):
        _run_at(api, _NOW + _DAY)


def test_retirement_preserves_history_and_does_not_block_active_channels(
    api: MemoryGitHub,
) -> None:
    target = "chilled-nixos-26.05"
    api.heads[chill.UPSTREAM, "nixos-26.05"] = "a"
    _run_at(api, _NOW)
    api.heads[chill.UPSTREAM, "nixos-26.05"] = "b"
    api.heads[chill.UPSTREAM, "nixos-unstable"] = "b"
    _run_at(api, _NOW + 7 * _DAY)
    assert api.saved is not None
    before = api.saved.channels[target].model_copy(deep=True)
    del api.heads[chill.UPSTREAM, "nixos-26.05"]
    _run_at(api, _NOW + 14 * _DAY)
    assert _mirror(api) == "b"
    assert api.ref(_REPOSITORY, target) == "a"
    assert api.saved.channels[target] == before


@pytest.mark.parametrize(
    "target", ["chilled-main", "chilled-state", "master", "chilled-nixos-26.05"]
)
def test_main_and_state_cannot_be_mirrored(api: MemoryGitHub, target: str) -> None:
    _run_at(api, _NOW)
    assert api.saved is not None
    api.saved.channels[target] = api.saved.channels["chilled-nixos-unstable"]
    with pytest.raises(ValueError, match="Unexpected journal mapping"):
        _run_at(api, _NOW + 7 * _DAY)


def test_only_supported_channels_are_discovered(api: MemoryGitHub) -> None:
    expected = {
        *_ALL_CHANNELS.values(),
        "nixos-26.05",
        "nixos-26.05-small",
        "nixos-27.05",
        "nixos-27.05-small",
    }
    excluded = {
        "nixos-25.11-small",
        "nixos-25.11",
        "nixos-27.06",
        "nixos-27.5",
        "nixos-27x05",
        "nixos-27.05-beta",
        "nixos-unstable-extra",
        "release-27.05",
        "master",
    }
    for upstream in expected | excluded:
        api.heads[chill.UPSTREAM, upstream] = "a"
    _run_at(api, _NOW)
    assert api.saved is not None
    assert set(api.saved.channels) == {f"chilled-{branch}" for branch in expected}
    _run_at(api, _NOW + 7 * _DAY)
    for branch in expected | excluded:
        assert api.ref(_REPOSITORY, f"chilled-{branch}") == (
            "a" if branch in expected else None
        )


@pytest.mark.parametrize(
    "approved", [["reviewed"], {"reviewed": ""}, {"reviewed": None}]
)
def test_workflow_approvals_require_a_map_with_review_references(
    approved: object,
) -> None:
    with pytest.raises(ValueError, match="review reference"):
        chill.GitHub(githubkit.GitHub(), approved)


@pytest.mark.parametrize(
    ("metadata", "valid"),
    [
        ({"fork": False}, False),
        ({"fork": True, "source": {"full_name": "other/project"}}, False),
        (
            {
                "fork": True,
                "source": {"full_name": chill.UPSTREAM},
                "default_branch": "master",
            },
            False,
        ),
        (
            {
                "fork": True,
                "source": {"full_name": chill.UPSTREAM},
                "default_branch": "chilled-main",
            },
            True,
        ),
    ],
)
def test_fork_network_and_default_branch_are_verified(
    metadata: dict[str, object], valid: bool
) -> None:
    api, _ = _http_api([("GET", f"repos/{_REPOSITORY}", 200, metadata)])
    if valid:
        api.require_fork(_REPOSITORY)
    else:
        with pytest.raises(ValueError):
            api.require_fork(_REPOSITORY)


def test_new_mirror_posts_exact_upstream_sha_without_creating_commit() -> None:
    api, http = _http_api(
        [
            (
                "GET",
                f"repos/{_REPOSITORY}/git/ref/heads/chilled-nixos-unstable",
                404,
                {},
            ),
            ("POST", f"repos/{_REPOSITORY}/git/refs", 200, {}),
        ]
    )
    api.publish_mirror(_REPOSITORY, "chilled-nixos-unstable", "upstream-sha", None)
    assert http.requests[-1] == {
        "ref": "refs/heads/chilled-nixos-unstable",
        "sha": "upstream-sha",
    }


def test_existing_mirror_uses_nonforced_ref_update() -> None:
    api, http = _http_api(
        [
            (
                "GET",
                f"repos/{_REPOSITORY}/git/ref/heads/chilled-nixos-unstable",
                200,
                _ref_response("a" * 40),
            ),
            (
                "PATCH",
                f"repos/{_REPOSITORY}/git/refs/heads/chilled-nixos-unstable",
                200,
                {},
            ),
        ]
    )
    api.publish_mirror(_REPOSITORY, "chilled-nixos-unstable", "new", "a" * 40)
    assert http.requests[-1] == {"sha": "new", "force": False}


def test_concurrent_update_prevents_write() -> None:
    api, http = _http_api(
        [
            (
                "GET",
                f"repos/{_REPOSITORY}/git/ref/heads/chilled-nixos-unstable",
                200,
                _ref_response("b" * 40),
            )
        ]
    )
    with pytest.raises(ValueError, match="Concurrent update"):
        api.publish_mirror(_REPOSITORY, "chilled-nixos-unstable", "new", "old")
    assert http.requests == [None]


@pytest.mark.parametrize(("tree", "valid"), [("reviewed", True), ("changed", False)])
def test_workflow_approval_is_read_by_immutable_upstream_revision(
    tree: str, valid: bool
) -> None:
    api, _ = _http_api(
        [
            (
                "GET",
                f"repos/{chill.UPSTREAM}/contents/.github?ref=upstream-sha",
                200,
                [{"name": "workflows", "type": "dir", "sha": tree}],
            )
        ],
        approved={"reviewed": "review reference"},
    )
    if valid:
        api.require_publishable("upstream-sha")
    else:
        with pytest.raises(ValueError, match="Unreviewed"):
            api.require_publishable("upstream-sha")


@pytest.mark.parametrize("timestamp", [_NOW.isoformat(), "2026-12-10T00:00:00"])
def test_journal_requires_timezone_on_first_observation(timestamp: str) -> None:
    journal = {
        "version": 1,
        "checked_at": _NOW.isoformat(),
        "channels": {
            "chilled-nixos-unstable": {
                "upstream": "nixos-unstable",
                "observations": [{"rev": "a", "first_seen": timestamp}],
            }
        },
    }
    response = {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(json.dumps(journal).encode()).decode(),
    }
    api, _ = _http_api(
        [
            (
                "GET",
                f"repos/{_REPOSITORY}/contents/observations.json?ref=state-sha",
                200,
                response,
            )
        ]
    )
    if timestamp == _NOW.isoformat():
        state = api.state(_REPOSITORY, "state-sha")
        assert (
            state.channels["chilled-nixos-unstable"].observations[0].first_seen == _NOW
        )
    else:
        with pytest.raises(ValueError, match="first_seen"):
            api.state(_REPOSITORY, "state-sha")


def test_state_is_an_orphan_commit_not_a_nixpkgs_commit() -> None:
    api, http = _http_api(
        [
            ("POST", f"repos/{_REPOSITORY}/git/trees", 200, {"sha": "tree"}),
            ("POST", f"repos/{_REPOSITORY}/git/commits", 200, {"sha": "state"}),
            ("GET", f"repos/{_REPOSITORY}/git/ref/heads/chilled-state", 404, {}),
            ("POST", f"repos/{_REPOSITORY}/git/refs", 200, {}),
        ]
    )
    api.save_state(
        _REPOSITORY, None, chill.Journal(version=1, channels={}, checked_at=_NOW)
    )
    assert http.requests[1] is not None
    assert http.requests[1]["parents"] == []
    assert http.requests[-1] == {"ref": "refs/heads/chilled-state", "sha": "state"}


@pytest.mark.parametrize(
    ("status", "result", "exception"),
    [
        (200, {"status": "diverged"}, ValueError),
        (403, {}, githubkit.exception.RequestFailed),
        (429, {}, githubkit.exception.RequestFailed),
    ],
)
def test_upstream_divergence_and_api_failure_are_not_ignored(
    status: int, result: dict[str, str], exception: type[Exception]
) -> None:
    api, _ = _http_api(
        [("GET", f"repos/{chill.UPSTREAM}/compare/old...new", status, result)]
    )
    with pytest.raises(exception):
        api.require_ancestor(chill.UPSTREAM, "old", "new")


def _run_at(
    api: MemoryGitHub,
    now: datetime.datetime,
    *,
    dry_run: bool = False,
) -> list[str]:
    return chill.synchronize(api, _REPOSITORY, lambda: now, dry_run=dry_run)


def _mirror(api: MemoryGitHub) -> str | None:
    return api.ref(_REPOSITORY, "chilled-nixos-unstable")


def _ref_response(sha: str) -> dict[str, object]:
    url = f"https://api.github.com/repos/{_REPOSITORY}/git"
    return {
        "ref": "refs/heads/chilled-nixos-unstable",
        "node_id": "test-ref",
        "url": f"{url}/refs/heads/chilled-nixos-unstable",
        "object": {"type": "commit", "sha": sha, "url": f"{url}/commits/{sha}"},
    }


_Responses = collections.abc.Iterable[tuple[str, str, int, object]]


def _http_api(
    responses: _Responses, *, approved: dict[str, str] | None = None
) -> tuple[chill.GitHub, ScriptedHTTP]:
    http = ScriptedHTTP(responses)
    client = githubkit.GitHub(
        "disposable-test-token",
        transport=httpx.MockTransport(http),
        http_cache=False,
        auto_retry=False,
    )
    return chill.GitHub(client, approved or {}), http


class MemoryGitHub:
    """Substitute storage and history only; run real observation/promotion rules."""

    def __init__(self) -> None:
        self.heads: dict[tuple[str, str], str] = {
            (chill.UPSTREAM, "nixos-unstable"): "a",
            (chill.UPSTREAM, "nixos-unstable-small"): "a",
        }
        self.is_fork = True
        self.approved = True
        self.saved: chill.Journal | None = None
        self.events: list[str] = []
        self.history = ["a", "b", "c", "d"]
        self.fail_publication = False
        self.fail_branch: str | None = None

    def upstream_heads(self) -> dict[str, str]:
        return {
            branch: sha
            for (repo, branch), sha in self.heads.items()
            if repo == chill.UPSTREAM
        }

    def require_fork(self, repository: str) -> None:
        if not self.is_fork:
            raise ValueError("Destination must be in the NixOS/nixpkgs fork network")

    def require_publishable(self, revision: str) -> None:
        if not self.approved:
            raise ValueError("Unreviewed upstream workflow tree")

    def ref(self, repository: str, branch: str) -> str | None:
        return self.heads.get((repository, branch))

    def state(self, repository: str, revision: str) -> chill.Journal:
        assert self.saved is not None
        return copy.deepcopy(self.saved)

    def require_ancestor(self, repository: str, older: str, newer: str) -> None:
        if self.history.index(older) > self.history.index(newer):
            raise ValueError("Non-fast-forward history")

    def save_state(
        self, repository: str, previous: str | None, state: chill.Journal
    ) -> None:
        self.events.append("save")
        self.saved = copy.deepcopy(state)
        self.heads[repository, chill.STATE_BRANCH] = "state-commit"

    def publish_mirror(
        self, repository: str, branch: str, revision: str, previous: str | None
    ) -> None:
        self.events.append("publish")
        if self.fail_publication or branch == self.fail_branch:
            raise RuntimeError("Publication interrupted")
        self.heads[repository, branch] = revision


class ScriptedHTTP:
    """Bounded HTTP responses test the REST adapter without live GitHub mutations."""

    def __init__(self, responses: _Responses) -> None:
        self.responses = iter(responses)
        self.requests: list[dict[str, object] | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path, status, body = next(self.responses)
        assert request.method == method
        assert str(request.url) == f"https://api.github.com/{path}"
        self.requests.append(json.loads(request.content) if request.content else None)
        return httpx.Response(status, json=body)
