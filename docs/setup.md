# my-ci setup wizard

The guided setup turns a fresh checkout into a running deployment. Use **`./setup.sh`** (wrapper) or **`uv run myci setup`**.

```sh
git clone https://github.com/alexhawat/my-ci.git
cd my-ci
./setup.sh
```

For automation and CI of the wizard itself:

```sh
MYCI_SETUP_TARGET=local \
MYCI_SETUP_URL=https://ci.example.com \
MYCI_TAILSCALE_LOGIN=you@example.com \
MYCI_WATCH_REPOS=org/repo \
MYCI_BUILD_REVIEW=0 \
./setup.sh --yes --dry-run
```

## Commands

| Command | Purpose |
|--------|---------|
| `myci setup` | Preflight, GitHub login, config, optional webhooks, deploy |
| `myci setup --reconfigure` | Replace stored settings (`runtime/myci-setup.json`) |
| `myci setup --dry-run` | Print the command plan without executing it |
| `myci setup --skip-deploy` | Auth and config only |
| `myci doctor` | Re-run preflight and compose status |

Configuration is stored in `runtime/myci-setup.json` (mode `0600`). GitHub tokens go to `runtime/github-token` via the same flow as `login.sh` (mode `0600`, never printed). An optional webhook HMAC secret is written to `runtime/webhook-secret`.

## GitHub token scopes

Setup runs `gh auth login` with classic scopes **`repo`**, **`read:org`**, and **`workflow`** when you are not already authenticated:

| Scope | Why my-ci needs it |
|-------|-------------------|
| `repo` | List and update pull requests, post commit statuses and comments, merge from the dashboard, and read workflow YAML from repositories. |
| `read:org` | List organization repositories when you enter `owner/repo` values during setup. |
| `workflow` | Cancel or observe GitHub Actions workflow runs when a repository opts in to [GitHub Actions pause](github-actions-pause.md). |

These match what the worker does through the GitHub REST and GraphQL APIs (`localci/github.py`). my-ci does not use your token to change repository settings except when you explicitly ask setup to create or update webhooks.

## Webhooks (optional)

The worker **polls** GitHub every 60 seconds by default. Webhooks are optional: setup can register a `pull_request` webhook pointing at `{LOCALCI_URL}/api/github/webhook` with a generated secret. That endpoint is reserved for a future push-triggered poll; until it exists, polling remains authoritative.

Webhook create/update is **idempotent**: an existing hook whose URL ends with `/api/github/webhook` is patched instead of duplicated.

## Deploy targets

### `local` (default)

1. `docker compose --profile build build app worker worker-image jobs-image`
2. Optionally `scripts/build_review.sh`
3. `docker image save` to `runtime/runner-image.tar`
4. `docker compose up -d app worker`
5. Wait for `/healthz`

Bind the dashboard with Tailscale or another authenticated ingress. Set `LOCALCI_URL` to the HTTPS origin clients use.

### `tailscale`

Runs the **local** steps, then:

- **`serve`** — `tailscale serve --bg --https=9443 http://127.0.0.1:8787` (tailnet-only)
- **`funnel`** — `tailscale funnel …` (public HTTPS, suitable for GitHub webhooks)

Setup explains the difference and does **not** change tailnet ACLs.

When optional dashboard login code is present (`localci.auth_service`), setup can offer **`MYCI_AUTH_ENABLED`** before **`serve`**, and **requires** a session secret plus at least one provider (GitHub OAuth or local admin) before **`funnel`**. On branches without that code, **`funnel`** prints a strong warning that the dashboard is public without login; non-interactive mode needs `--accept-public-funnel` with `--yes`.

### `fly` (EXPERIMENTAL)

**EXPERIMENTAL:** stock my-ci needs the host Docker socket; Fly Machines do not provide it, so CI workflow jobs may not run. Setup prints a warning and asks for confirmation; with `--yes` you must pass **`--accept-experimental`**.

Generates `fly.toml` when missing, runs `fly launch --no-deploy`, imports secrets from `.env` without echoing them, and `fly deploy`. A `localci_data` volume is mounted at `/data`. **Fly may bill** for running machines.

Run `myci setup --dry-run --target fly --accept-experimental` and review the plan before spending money.

## Re-running setup

If `runtime/myci-setup.json` exists, setup offers to keep or replace it. Use `--reconfigure` to skip the prompt.

`myci doctor` checks Docker, Compose, `gh`, GitHub auth, and running Compose services.

## Dashboard login and setup

When the optional-login code is merged, setup detects it automatically. Until then, **`funnel`** without login requires an explicit acknowledgement (or `--accept-public-funnel` with `--yes`). Polling remains the default GitHub sync path regardless.

## Manual quick start

The [README](../README.md#quick-start) still documents the manual `login.sh` and Compose flow if you prefer not to use the wizard.