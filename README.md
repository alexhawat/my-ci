# My CI

**my-ci** runs pull-request workflows on your Docker host and reports results to GitHub.
Use the private dashboard to watch checks, retry runs, review changes with mergeCraft or automate merges.

## Contents

[Quick start](#quick-start) · [Architecture](#architecture) · [Operator guide](#operator-guide) ·
[Development](#development) · [Repository CI](#ci-and-review-of-this-repository) · [License](#license)

## Quick start

### Prerequisites

- A dedicated, single-user Linux x86-64 host with Docker and Docker Compose; local users and containers must be trusted.
- Python 3.12 or newer and `uv` for the setup wizard and development.
- GitHub CLI for authentication.
- Tailscale Serve, or an equivalently strict authenticated local ingress.
- Internet access for source, packages, images, and configured model providers.

**Trust every contributor whose code runs here with host-root access.** Privileged CI jobs
can reach stored credentials. Read [Security](SECURITY.md) before connecting a repository.

### Getting started

Clone the repository into the directory you will run it from. The fastest path is the setup wizard; it runs preflight checks, GitHub login (same token flow as `login.sh`), writes `.env`, and starts Compose (or Tailscale / Fly when you choose those targets). See [docs/setup.md](docs/setup.md) for scopes, non-interactive flags, and per-target notes.

```sh
git clone https://github.com/alexhawat/my-ci.git
cd my-ci
./setup.sh
```

Dry-run the plan without touching Docker or GitHub:

```sh
MYCI_SETUP_TARGET=local MYCI_SETUP_URL=https://ci.example.com MYCI_TAILSCALE_LOGIN=you@example.com \
  ./setup.sh --yes --dry-run
```

See [setup](docs/setup.md) for ingress, experimental targets and authentication.
Start with **Watch** to see a repository's checks without running its code.

## Architecture

```text
Private ingress → Dashboard ↔ SQLite queue and history ↔ Execution worker ↔ GitHub
                                                          ├─ CI worker → disposable Docker jobs
                                                          ├─ Optional review → model provider
                                                          └─ Optional fix agent → worker relay
```

The execution worker controls host Docker. The dashboard has no Docker socket.
Per-run networks isolate jobs from other runs, but all share the host kernel.
See [runtime boundaries and bot approvals](docs/reference/operations.md#architecture).

## Operator guide

Start with [setup](docs/setup.md), then choose the controls you need.

**Run the service**

- <a id="features"></a>[Features](docs/reference/operations.md#features)
- <a id="quick-start-manual"></a>[Quick start (manual)](docs/reference/operations.md#quick-start-manual)
- <a id="logs"></a>[Logs](docs/reference/operations.md#logs)

**Configure repositories and workers**

- <a id="configuration"></a>[Configuration](docs/reference/configuration.md#configuration)
- <a id="optional-dashboard-login"></a>[Optional dashboard login](docs/reference/configuration.md#optional-dashboard-login)
- <a id="review-token-ceiling"></a>[Review token ceiling](docs/reference/configuration.md#review-token-ceiling)
- <a id="skip-review-for-matching-diffs"></a>[Skip review for matching diffs](docs/reference/configuration.md#skip-review-for-matching-diffs)
- <a id="optional-lightweight-job-image"></a>[Optional lightweight job image](docs/reference/configuration.md#optional-lightweight-job-image)
- <a id="repository-credentials"></a>[Repository credentials](docs/reference/configuration.md#repository-credentials)
- <a id="execution-limits"></a>[Execution limits](docs/reference/configuration.md#execution-limits)
- <a id="updating-from-the-dashboard"></a>[Updating from the dashboard](docs/reference/configuration.md#updating-from-the-dashboard)
- <a id="agent-access-api--mcp"></a>[Agent access (API + MCP)](docs/reference/configuration.md#agent-access-api--mcp)
- <a id="settings-and-the-mergecraft-add-on"></a>[Settings and the mergeCraft add-on](docs/reference/configuration.md#settings-and-the-mergecraft-add-on)
- <a id="workflow-sources"></a>[Workflow sources](docs/reference/configuration.md#workflow-sources)
- <a id="workflow-overrides"></a>[Workflow overrides](docs/reference/configuration.md#workflow-overrides)
- <a id="images"></a>[Images](docs/reference/configuration.md#images)

**Monitor and merge**

- <a id="github-ci-and-merging"></a>[GitHub CI and merging](docs/reference/merging.md#github-ci-and-merging)
- <a id="auto-merge"></a>[Auto-merge](docs/reference/merging.md#auto-merge)

Off by default. Auto-merge and lanes warn on `ADMIN`, which can bypass branch protection.
Use Write or disable administrator bypass in GitHub rules. Automation refuses drafts, forks,
stale heads, incomplete or failing required checks, unsafe merge states and missing review
decisions. A clean, approved head can pass. Requested changes block it even for admins.
Agent changes require a human with write access to approve the exact head.

- <a id="merge-lanes"></a>[Merge lanes](docs/reference/merging.md#merge-lanes)
- <a id="watching-a-repository"></a>[Watching a repository](docs/reference/merging.md#watching-a-repository)

**Review**

- <a id="review-behavior"></a>[Review behavior](docs/reference/reviews.md#review-behavior)

Review image source revision: `367adc9618feb1d19d307cda87d6316a64ad2a46` (editor contract 2).

- <a id="reviews-a-ci-workflow-runs"></a>[Reviews a CI workflow runs](docs/reference/reviews.md#reviews-a-ci-workflow-runs)

**Recover data**

- <a id="logs-artifacts-and-retention"></a>[Logs, artifacts, and retention](docs/reference/operations.md#logs-artifacts-and-retention)
- <a id="failure-records"></a>[Failure records](docs/reference/operations.md#failure-records)
- <a id="seen-before"></a>[Seen before](docs/reference/operations.md#seen-before)
- <a id="measuring-the-search-for-precedents"></a>[Measuring the search for precedents](docs/reference/operations.md#measuring-the-search-for-precedents)
- <a id="backup-and-recovery"></a>[Backup and recovery](docs/reference/operations.md#backup-and-recovery)
- <a id="create-an-encrypted-backup"></a>[Create an encrypted backup](docs/reference/operations.md#create-an-encrypted-backup)
- <a id="rehearse-recovery"></a>[Rehearse recovery](docs/reference/operations.md#rehearse-recovery)

## Development

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
node --check localci/static/app.js
node --test tests/*.mjs
```

Tests use temporary databases, synthetic workflow fixtures, and mocked GitHub endpoints. They do not require real repository credentials or paid model calls. Docker smoke scripts create local fixture repositories and should be run only in a suitable disposable Docker environment.

See [TESTING.md](TESTING.md) for validation guidance and [SECURITY.md](SECURITY.md) before deployment.

See [verification](docs/reference/verification.md) for focused checks.

## CI and review of this repository

Target `test` with feature PRs. After the integration checks pass, open a PR
from this repository’s `test` branch to `main`. The [merge source check](.github/workflows/merge-source.yml)
rejects other sources. The [promotion checks](.github/workflows/ci.yml)
add Chromium and dependency review. [Hosted review](.github/workflows/mergecraft.yml)
runs on PRs to `main`.

Check [repository policy](docs/repository-security.md) against live GitHub settings.
The [runtime smoke runner](docs/runtime-smoke.md), hosted review credentials and
[release publication](docs/releases.md) require operator setup. Workflow files alone
do not establish activation.

## License

MIT. See [LICENSE](LICENSE).
