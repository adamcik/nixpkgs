# Nixpkgs chilled

Unchanged upstream Nixpkgs commits, published only after seven days of observation on
their upstream channel. Daily promotion adds up to another day of delay; GitHub
scheduling delays and failures can extend that further.

| Branch                         | Upstream                                                  |
| ------------------------------ | --------------------------------------------------------- |
| `chilled-main`                 | Independent automation; fork's default branch             |
| `chilled-state`                | Independent observation journal; written by the publisher |
| `chilled-nixos-YY.MM`          | `NixOS/nixpkgs:nixos-YY.MM`                               |
| `chilled-nixos-YY.MM-small`    | `NixOS/nixpkgs:nixos-YY.MM-small`                         |
| `chilled-nixos-unstable`       | `NixOS/nixpkgs:nixos-unstable`                            |
| `chilled-nixos-unstable-small` | `NixOS/nixpkgs:nixos-unstable-small`                      |

Each run discovers May (`.05`) and November (`.11`) releases from 26.05 onward,
including their `-small` variants. Each new branch starts its own seven-day warmup. Use
a concrete mirror branch, never the default automation branch:

```nix
inputs.nixpkgs.url = "github:adamcik/nixpkgs-chilled/chilled-nixos-26.05";
```

Flake lockfiles still pin exact commits. Mirrored commits retain upstream hashes, so
ordinary upstream binary caches continue to apply. The small channels retain their
upstream tradeoff: faster advancement but fewer packages prebuilt.

## Publication rules

Age starts when this publisher first observes a revision on a specific channel, not when
Git says the commit was created. Each channel ages independently. The first run creates
observations only; no mirror is published before the full seven-day warmup. Daily
observations can skip intermediate upstream revisions.

The publisher saves observations before changing mirrors. Interrupted runs are safe to
retry, but publication across branches is not atomic. If a stable branch disappears, the
publisher preserves its mirror and journal without advancing it. A returning branch must
continue its previous history. Both upstream and mirror histories must fast-forward.
Unexpected mirrors, missing unstable branches, clock rollback, and upstream rewrites
stop publication rather than silently resetting policy. Do not delete or edit
`chilled-state` to recover from errors; review the discrepancy first. There is no
automated cooldown bypass.

The destination must be a real fork in `NixOS/nixpkgs`' GitHub network, with
`chilled-main` as its default branch. GitHub shares Git objects within the network:
publication only creates or advances refs to existing upstream SHAs through its REST
API. No Nixpkgs history is cloned, uploaded, or built. Only the small automation branch
is checked out. Existing contribution branches are not changed. No separate repository
or seed import is required.

The workflow authenticates as a GitHub App, not a personal access token. It mints a
short-lived installation token restricted to this repository and requests Contents and
Workflows write access. The action revokes the token when the job finishes. No token is
stored as a secret or written to Git configuration. The App's private key remains a
secret; App authentication does not eliminate that credential dependency.

The `chilled-publisher` GitHub environment must restrict deployment branches to exactly
`chilled-main`. It holds the `CHILLED_APP_PRIVATE_KEY` secret (PEM format), and the
`CHILLED_APP_CLIENT_ID` variable identifies the App. Keep the private key out of
repository-wide secrets so upstream branches cannot access it by naming this secret.
Environment settings and App installation require separate provisioning before
activation.

App-generated ref updates can trigger upstream workflows. Before publication, the
publisher requires the Git tree hash of `.github/workflows` in
`approved-workflow-trees.json`. The map starts empty: publication is blocked until
review. Approve a tree only after verifying that none of its workflows can run on
mirror-branch pushes, including indirect workflow triggers. Store the review reference
as the map's value. Any workflow change requires new review. The approval file must come
from the trusted automation branch, not upstream.

The daily run reads branch tips, ancestry comparisons, workflow-directory metadata, and
the small observation journal. It writes one state commit and updates eligible mirrors.
Costs are API requests and runner startup rather than Nixpkgs transfer volume. The
schedule requires Actions to be enabled on the fork; GitHub may disable scheduled
workflows after prolonged repository inactivity. Watch run failures and missing daily
runs through your monitoring system; this project does not provision an external
monitor.

Cooldowns provide reaction time, not vulnerability screening. They also delay security
fixes. If an urgent fix cannot wait, explicitly review and pin an upstream revision in
the consuming configuration through its normal change process.

## Development

```sh
nix develop
nix fmt
nix flake check
uv run --locked ty check
uv run --locked pytest
uv run --locked python chill.py --help
gh actions-lock --verify
```

Both workflows verify `.github/workflows/actions.lock` before running setup actions.
After changing action dependencies, regenerate it with
`gh actions-lock --no-interactive --no-narrow` and review the resulting pins.

The tests use controlled time and in-memory GitHub storage for promotion rules, plus
scripted HTTP responses for REST request contracts. They do not contact GitHub or
publish external changes. Live ref publication and GitHub App installation remain
activation checks, not claims established by local tests.

## License

Automation is licensed under Apache-2.0. Mirrored Nixpkgs content retains its upstream
licenses.
