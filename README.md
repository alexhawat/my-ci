# My CI

The service, its dashboard and the results it posts to GitHub are all named **my-ci**. It used to be called Local CI; the Python package (`localci`), `LOCALCI_*` environment variables, image tags and container names keep that name.

Self-hosted pull-request CI, optional mergeCraft reviews, and a private web dashboard. Jobs run in disposable Docker containers on your infrastructure; GitHub supplies source and receives results but provides no runners or compute.

## Features

- Polls open, non-draft, same-repository pull requests.
- Offers a **Backup CI** repository mode that watches PRs and runs selected workflows locally when the hosted run stays missing, queued or unreachable. Configure the grace period per repository. [Backup CI setup and my-ci example](docs/backup-ci.md).
- Shows the checks and statuses GitHub itself reports for every open PR (GitHub Actions and other integrations) next to the local result, including draft and fork PRs that do not run locally.
- Watches a repository without running anything: **Watch** lists its PRs and their GitHub CI on the dashboard only.
- Merges a PR from the dashboard through GitHub, bound to the commit you reviewed.
- Optionally auto-merges labelled PRs per repository once every check, my-ci's own result and its review have passed (see [Auto-merge](#auto-merge)).
- Optionally collects matching PRs (by author or label) on a staging branch per repository, merges the green ones there and promotes the staging branch to the target on a schedule, also on watched-only repositories (see [Merge lanes](#merge-lanes)).
- Runs selected Linux GitHub Actions workflows with pinned `act` compatibility fixes, from `.github/workflows/`, any other YAML file in the repository, or a file you upload or paste.
- Supports matrices, parallel jobs, PostgreSQL services, browser tests, and artifacts.
- Runs optional mergeCraft AI review alongside CI. In Repositories → Configure → mergeCraft, enable **Run CI workflows only after mergeCraft passes** to gate new attempts. Under Workflows & limits, you can also require earlier selected workflows to pass before later workflows run.
- Opens a **mergeCraft** tab when the add-on is on: every repository with where its reviewers come from and the first blocker, and the hosted mergeCraft editor in a sandboxed frame. my-ci settings save at once; a base-config change opens one pull request. [The mergeCraft tab](docs/mergecraft-tab.md).
- Publishes commit statuses, bounded CI comments, and native review summaries.
- Encrypts locally configured credentials and redacts known values (and, on a best-effort basis, their common encodings) from logs and PR comments; CI artifacts are not redacted.
- Checks the public GitHub Status feed every five minutes. The dashboard links active incidents and flags matching observations on monitored repositories and open PRs. [Incident reporting](docs/github-status.md).
- Provides cancellation, bounded retries, history, logs, artifacts, analytics, and backups.
- Lets the operator replace a repository's workflow file with a versioned local override.
- Separates the dashboard from the execution service and its Docker socket.

This is not universal GitHub Actions compatibility. Windows and macOS jobs, reusable workflows, custom checkout/submodules/LFS, OIDC, deployment environments, and enabled CodeQL jobs require additional adapters and are rejected explicitly. Fork pull requests are visible but do not execute.

## Architecture

The FastAPI dashboard and execution worker share a versioned SQLite database and durable queue. Each run receives fresh outer containers. The run's privileged CI worker is on its own Docker bridge network, so the CI workers of concurrent runs cannot reach each other over the network. The run's review container is not attached to that network: it uses Docker's default bridge and needs only outbound access to the model provider, so PR code in the CI worker has no direct network path to it. CI jobs use a disposable inner Docker daemon; optional review runs in a separate container with separate credentials and artifact namespaces. A lane's fix agent runs the same way, in an unprivileged container that receives the repository's model credentials only: never the GitHub token or CI secrets; the worker itself checks and pushes what the agent changed. That container can reach the network, so give it a dedicated model key with a provider-side spend limit.

The dashboard has no Docker socket, but the execution worker has host Docker access and starts `--privileged` Docker-in-Docker workers (or, with `LOCALCI_WORKER_RUNTIME=sysbox-runc`, Sysbox system containers). Per-run networks are not a host boundary and do not change this: **PR code is effectively root on the host.** It can access the host data volume and every stored credential, regardless of which values a job references. Enable only repositories and contributors you would trust with host-root access.

Bot-authored PRs (GitHub user type `Bot` or a login ending in `[bot]`, such as Dependabot) do not run automatically. my-ci records a blocked run, "awaiting operator approval"; after reviewing the change, start it from the dashboard with **Retry latest PR** or **Run selected as new runs**. The approval applies to the exact revision of that held run: if the PR's head or base commit has changed since (the bot pushed, or the base branch moved), the retry is refused and the new revision's own held run must be reviewed and started. An approval counts as one attempt in the retry budget. A system-ended run of a bot-authored PR is re-queued automatically only if an operator had started that revision or the repository allows automatic bot runs; otherwise a new held run awaits approval (see [Execution limits](#execution-limits)). The per-repository setting `run_bot_prs` (off by default) restores automatic runs for that repository and starts PRs that are currently held.

## Prerequisites

- A dedicated, single-user Linux x86-64 host with Docker and Docker Compose; local users and containers must be trusted.
- Python 3.12 or newer for local development.
- GitHub CLI for authentication.
- Tailscale Serve, or an equivalently strict authenticated local ingress.
- Internet access for source, packages, images, and configured model providers.

## Getting started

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

The **`fly`** target is **EXPERIMENTAL** (no host Docker socket on Fly Machines). **`--accept-experimental`** is required with `--yes`. Optional GitHub webhooks stay off by default: the receiving endpoint is not implemented yet (see `docs/setup.md`), so polling remains authoritative.

`myci doctor` re-runs preflight and health checks after you deploy.

## Quick start (manual)

The commands below run from the checkout root; Compose reads `.env` and `runtime/` there.

```sh
git clone https://github.com/alexhawat/my-ci.git
cd my-ci
cp .env.example .env
```

Edit `.env` and set the exact externally visible dashboard URL and permitted Tailscale login. Then build the images and prepare the local runner:

```sh
bash login.sh
docker compose --profile build build app worker worker-image jobs-image
bash scripts/build_review.sh
docker image save -o runtime/runner-image.tar localci-jobs:1
docker compose up -d app worker
```

Bind only the local backend with your authenticated ingress. For Tailscale Serve:

```sh
tailscale serve --bg --https=9443 http://127.0.0.1:8787
```

Set `LOCALCI_URL` to the complete external origin, including `:9443`; write requests reject a mismatched `Origin`. An alternative ingress must strip every client-supplied `Tailscale-User-Login` header and insert the authenticated identity itself. The application cannot distinguish a forged header from a trusted proxy on a multi-user host.

Open the configured dashboard URL, select **Manage → Repositories → Configure**, choose CI workflows, add any required variables and credentials, and explicitly enable the repository. Repositories start disabled. To see a repository's PRs and GitHub CI without running anything, choose **Watch** instead (see [Watching a repository](#watching-a-repository)). mergeCraft review appears in **Configure** once it is added under **Settings → Integrations**. The dashboard URL is included in public commit statuses and PR comments, so do not use a hostname you need to keep private.

## Logs

Open **Logs** in the main navigation to inspect dashboard and execution worker diagnostics, the latest retained update helper output, or a specific workflow run. Copy and Download include the full retained log for the selected source. Export all logs downloads a single file with the retained service, update, and workflow run output. The dashboard and worker each keep three rotating files of about 1 MiB in the data volume. Service diagnostics start accumulating after upgrading to a version with the Logs tab. Earlier container output is available through Docker while it is retained there.

The **Timeline** combines system events and workflow runs. Filter by level, tag, repository, PR number, run attempt, or merge SHA, and search message text and identifiers. A merge is numbered by its GitHub PR and includes the merge commit SHA when known. Run attempts are counted per PR revision. Use **Older events** to continue searching previous batches. The worker gradually indexes older raw-only run logs after upgrade. **Raw output** and exports can be used while indexing runs.

## Configuration

- `LOCALCI_URL`: exact external dashboard origin, without a trailing slash.
- `LOCALCI_HOST_LABEL`: generic display name for the worker.
- `LOCALCI_TAILSCALE_LOGIN`: exact identity allowed by the dashboard when optional login is off (`MYCI_AUTH_ENABLED` unset or false).
- `LOCALCI_NESTED_DNS` (optional): comma-separated DNS server IP addresses, passed as the nested Docker daemon's `--dns`, so they apply to every container that daemon starts, including all CI job steps. When it is unset, steps of jobs without `services:` use the worker's own resolver; containers on the nested daemon's user-defined networks (jobs that declare `services:`, `docker compose`, `docker network create`) resolve through its embedded resolver, which forwards to the worker's resolver; only containers on its default bridge (plain `docker run`, `docker build`) fall back to public DNS. Set it if such containers must resolve internal names or public DNS is unreachable.

- `LOCALCI_NESTED_BIP` and `LOCALCI_NESTED_ADDRESS_POOL` (optional): the nested Docker daemon's `--bip` (an IPv4 address with prefix) and `--default-address-pool` base (an IPv4 network of /24 or larger, split into /24 networks). When unset, the nested daemon uses Docker's default bridge range. Set both to ranges unused on the host and its networks when the host's Docker daemon sends container DNS to a resolver on the host's own `docker0` (its `daemon.json` `"dns"` set to the `docker0` address): the nested `docker0` otherwise takes that same address, the worker's lookups reach its own bridge, and every image pull inside CI fails with `lookup … on 127.0.0.11:53: server misbehaving`.
- `LOCALCI_WORKER_RUNTIME` (optional): `privileged` (default) runs CI workers as `--privileged` Docker-in-Docker; `sysbox-runc` runs them as [Sysbox](https://github.com/nestybox/sysbox) system containers, which the host must have installed and registered as a Docker runtime. Sysbox workers run in a user namespace without `--privileged`. `docker cp` cannot write into them, so the controller streams files with tar instead. Use Sysbox 0.7.2 or later: earlier versions can break a worker's Docker mid-run. [SECURITY.md](SECURITY.md) says what this does and does not change.

These are read from `.env`. The following are internal container paths and image names. `compose.yaml` sets only `LOCALCI_REVIEW_IMAGE`; the others use the defaults built into the code, so they matter only when running the services outside Compose:

- `LOCALCI_DATA`: data directory, default `/data`.
- `LOCALCI_TOKEN_FILE`: GitHub token file, default `/run/secrets/github-token`.
- `LOCALCI_WORKER_IMAGE`: disposable CI worker image, default `localci-worker:1`. Set this alongside `LOCALCI_WORKER_RUNTIME` to select a custom Sysbox-compatible image and runtime pair.
- `LOCALCI_REVIEW_IMAGE`: review image. Compose sets `localci-review:1`; outside Compose it is required when review is enabled.

`LOCALCI_SMOKE_GH_AUTH=1` is required to run `smoke.py` and `smoke_artifacts.py`; see [TESTING.md](TESTING.md).

### Optional dashboard login

Off by default. When `MYCI_AUTH_ENABLED` is true, the dashboard and API require a signed session cookie. If `LOCALCI_TAILSCALE_LOGIN` is also set, both a valid session and the matching `Tailscale-User-Login` header are required (defense in depth). `/healthz`, `/static/*`, and `/auth/*` stay open without a session. Agent HTTP/MCP access still uses Bearer tokens.

- `MYCI_AUTH_ENABLED`: turn dashboard login on.
- `MYCI_SESSION_SECRET`: required when auth is on; signs session cookies.
- `MYCI_SESSION_MAX_AGE` (optional): session lifetime in seconds, default `604800` (seven days).
- `MYCI_SECURE_COOKIES` (optional): force `Secure` cookies; defaults to on when `LOCALCI_URL` uses HTTPS.
- `MYCI_GITHUB_CLIENT_ID` and `MYCI_GITHUB_CLIENT_SECRET`: GitHub OAuth app credentials for “Sign in with GitHub”. Set the callback URL to `{LOCALCI_URL}/auth/github/callback`.
- `MYCI_GITHUB_ALLOWLIST` (required when GitHub OAuth credentials are set): comma-separated numeric GitHub account IDs such as `id:42` or active membership in `org:ORG_NAME`. Each grant gives full dashboard access. Bare logins prevent startup.
- `MYCI_LOCAL_AUTH_ENABLED`: enable the email/password form.
- `MYCI_SIGNUP_ENABLED` (optional): allow self-registration when `MYCI_LOCAL_AUTH_ENABLED` is also on, default off.
- `MYCI_SIGNUP_ALLOWLIST` (required when signup is on): comma-separated email addresses and/or `@domain` suffixes allowed to register.
- `MYCI_SIGNUP_MAX_PER_WINDOW` (optional): max successful sign-ups per rolling window across all accounts, default `5`.
- `MYCI_SIGNUP_WINDOW_SECONDS` (optional): rolling window for the global signup cap, default `3600`.
- `MYCI_SIGNUP_TOKEN_TTL_SECONDS` (optional): lifetime of emailed signup confirmation links, default `1800`.
- `MYCI_PUBLIC_BASE_URL` (required when signup is on): external dashboard origin used in signup emails (not derived from request `Host`).
- `MYCI_SMTP_HOST` and `MYCI_SMTP_FROM` (required when signup is on): outbound SMTP for signup confirmation messages.
- `MYCI_SMTP_PORT` (optional): default `587` (STARTTLS). Port `465` uses implicit TLS unless `MYCI_SMTP_STARTTLS` is set.
- `MYCI_SMTP_USERNAME` / `MYCI_SMTP_PASSWORD` (optional): SMTP AUTH credentials.
- `MYCI_SMTP_STARTTLS` (optional): default on for port 587, off for 465.

Self-service signup is email-verified: `POST /auth/signup` accepts only an email and emails a one-time link; opening the link shows a password form; the account is created only after `POST /auth/signup/verify` succeeds.
- `MYCI_ADMIN_EMAIL` and `MYCI_ADMIN_PASSWORD` (optional): seed the first local admin on startup when no such user exists.
- `MYCI_LOGIN_MAX_FAILURES` and `MYCI_LOGIN_LOCKOUT_SECONDS` (optional): local login rate limits.

**Upgrading GitHub login to schema 14**

1. Stop all database writers, back up the data volume and verify a restore in isolation. Set `LOCALCI_URL` to the external HTTP(S) base including any proxy prefix. Use HTTPS beyond local development. Register the matching callback shown above. A login attempt expires after ten minutes and starting another in the same browser replaces its verifier.
2. Independently confirm each numeric ID using trusted historical records or the known owner's authenticated GitHub profile through a verified channel. A lookup of the old login alone is unsafe because logins can be reassigned. Replace individual grants with `id:NUMBER`. Review organization grants separately.
3. Before allowing traffic, run `python -m localci.oauth_identity /data/localci.db list` in the upgraded environment with the existing data volume mounted. This migrates the database, clears in-flight OAuth attempts, revokes legacy GitHub sessions and lists unlinked dashboard IDs with their former logins. Local accounts are preserved.
4. For each confirmed pair run `python -m localci.oauth_identity /data/localci.db relink USER_ID --verified-github-id NUMBER`. Unconfirmed accounts remain unlinked. Duplicate assignments and changes to existing links are refused. Resolve account conflicts offline. Restart services and check sign-in with the verified account.
5. For rollback, stop all services and restore the verified pre-upgrade volume before running the older release. Keep GitHub login disabled on that release because it trusts mutable logins. Keep dashboard authentication enabled with a tested local admin.

Create additional local users with `docker compose exec app python -m localci.auth_cli create-user --email you@example.com`.

Do not place credentials in `.env.example`, Compose, workflow YAML, or documentation. `login.sh` copies the current GitHub CLI token into the ignored, mode-0600 `runtime/github-token` file without printing it or placing it in command arguments.

### Review token ceiling

Repository settings expose an optional **Review token ceiling** (1–100,000,000). This is an operator-controlled override: the worker writes it into its trusted review config with zero tolerance and a flat round multiplier, and pins the same value in the review process environment. Other base settings and all review gates remain intact. Blank preserves the trusted base budget. PR-head config cannot change its own review policy. Settings are snapshotted per run; save and Retry to apply a new ceiling. The startup log identifies the operator override. Usage arrives after each response, so the final in-flight response may exceed the limit.

### Skip review for matching diffs

Set `review.skipWhenOnly` in the base branch's `.mergecraft/config.yaml` to skip
mergeCraft when every changed path in a nonempty PR diff matches one of the
listed case-sensitive globs. Patterns match full paths relative to the
repository root. For example, `review: {skipWhenOnly: ["execution_files/**"]}`
covers an input-only PR. A cross-directory rename counts as a change at both
paths, and an unreadable diff keeps the normal review path.

my-ci records the skip and runs the configured CI workflows. CI failures
still fail the run. The worker reads the rule before scheduling review and
uses the base commit from the run snapshot.

The review step and the status description say **skipped by policy**. When the
repository has **CI requires a passing mergeCraft review** on, such a skip meets
that requirement: the base branch decided the diff needs no review. CI runs, and
the run ends with CI's result. Auto-merge accepts it too, because no review
exists to fail the threshold. Every other skip still holds CI back and leaves the
run blocked. That covers a Dependabot exemption, review turned off,
misconfiguration, a missing provider credential, and a rule found only in the PR
head. A failed or inconclusive review also holds CI back.

### Optional lightweight job image

A repository with a lightweight workflow for the paths covered by
`review.skipWhenOnly` can set the my-ci repository variable
`LOCALCI_LIGHTWEIGHT_JOBS` to `true`. Configure this only for workflows whose
`ubuntu-latest` and `ubuntu-24.04` jobs on that path need the lightweight image's
Bash, Git, Python 3, Node.js 24 and Docker CLI. my-ci uses the normal per-run
Docker worker and swaps only the job image archive. A mixed diff, a Dependabot
exemption, or an unavailable archive uses the standard image.

Build and archive the image on the Docker host that runs my-ci:

```sh
docker compose --profile build build lightweight-jobs-image
docker image save -o runtime/lightweight-runner-image.tar localci-jobs-lightweight:1
docker compose -f compose.yaml -f compose.lightweight.yaml up -d app worker
```

For a custom deployment, mount that archive read-only at
`/opt/localci/lightweight-runner-image.tar` in the execution worker. You can
include any pinned Docker images the lightweight jobs use in the same
`docker image save` command to seed their layers before the workflow runs.

### Repository credentials

The dashboard separates two credential scopes:

- **CI workflows** supply `secrets.NAME` to workflows that reference it.
- **Review only** supplies model-provider settings to mergeCraft.

Values are encrypted, write-only, and never imported automatically from GitHub Actions. Each workflow's secrets file contains only the secrets that workflow references (plus the host GitHub token for every selected workflow when host GitHub login is enabled) and is present in the worker only while that workflow runs; between workflows of one run, every container of the nested Docker daemon is removed before the next workflow's secrets file is copied in. A workflow that reads secrets dynamically (`toJSON(secrets)`, `secrets.*`, or `secrets[<expression>]`) receives every CI secret. This limits exposure; it is not a sandbox boundary. Jobs of the same workflow share those secrets, and host-root-equivalent PR code can still reach every stored credential. Use narrow test credentials.

The optional host GitHub login grants CI jobs all permissions of that login; workflow YAML `permissions` does not narrow it under `act`. Leaving it disabled keeps the token out of CI jobs, but once `login.sh` has run the token file exists on the host, where PR code can read it regardless of the setting. Use a dedicated low-privilege GitHub account and token.

Results reach GitHub as a `my-ci` commit status posted with the worker's GitHub login; no GitHub App is needed. To publish a `my-ci` Check Run instead, connect a GitHub App under **Manage → Settings → Reporting → Configure GitHub App**. Any App you own works (it need not be a mergeCraft App, although one you already use for mergeCraft can be reused) if it has Checks read/write permission and is installed on the repository; repositories it is not installed on keep getting commit statuses. Provide its App ID and an RSA private key. **Disconnect App** deletes the stored credentials and goes back to commit statuses. App credentials are not passed to CI or review containers, but they are stored in the data volume, which host-root-equivalent PR code can read.

The status context and Check Run were called `local-ci` before they were renamed to `my-ci`. A PR whose head commit already has a `local-ci` result gets `my-ci` from its next run, and the old result is retired so it does not stay beside the new one:

- Check Run: a run that started under `local-ci` is renamed to `my-ci` in place when it is next updated, so no second run appears. Any other `local-ci` Check Run from the same App on that commit is completed as **neutral**, titled "Renamed to my-ci".
- Commit status: a status cannot be deleted or made neutral, so the `local-ci` context on that commit is set once to success with the description "Renamed to my-ci; see the my-ci result for this commit." The `my-ci` status beside it carries the real result.

Nothing is changed until my-ci next publishes for that commit, so a PR that is not re-run keeps its `local-ci` result. Branch protection, rulesets or tools that require `local-ci` need to require `my-ci` instead, because the retired context reports success whatever the new result is. Disconnecting the App before an old Check Run has been retired leaves it in place, since only that App can change it.

Enable **Settings → Integrations → mergeCraft AI review** to reveal **mergeCraft** at the bottom of a repository’s **Configure** dialog. CI workflow credentials have their own section. An empty reviewer pipeline uses the trusted base roster and its existing review credentials.

Reviewers are edited in the **mergeCraft** tab. The **Configure** dialog keeps the reviewer summary and an **Edit in mergeCraft** link, and a save from that dialog leaves the stored pipeline unchanged. Use the tab to add or remove reviewers, add up to two ordered backups per reviewer, edit a slot’s label, provider model or API key, reorder reviewers, and set parallel reviewers, a per-reviewer lens, timeout or "required" flag. Each model slot keeps its own key through mergeCraft’s native `credentialEnv` binding, so the same model can appear twice with different keys. Rows run under the review’s shared budget and timeout; eligible provider failures can advance a chain, while blocking findings and exhausted budgets remain blocking. Retries use the latest saved graph. Queued runs retain their graph and read the current credential values at execution.

**Preview and try.** In the mergeCraft tab the operator picks an open pull request my-ci already knows. **Preview** shows which reviewers would run, in which order and with which first model, and whether my-ci would skip the review for the pipeline being edited (saved or not): review off, Dependabot, bot hold, or `review.skipWhenOnly` when the base config has globs — my-ci stores no diff path list, so the tab says it decides that when the run fetches the diff instead of guessing. Preview reads only stored pull-request data and the draft, makes no GitHub call, no model call and writes no audit row. **Try** starts a real review of the chosen pull request with the saved pipeline after a native confirmation that names the repository and pull request and warns that unsaved changes are not used. It is an ordinary my-ci retry of the latest run of that pull request: the same queue, retry budget, pause and disabled-repository checks, bot-approval rule and revision check, and it appears in run history. A pull request my-ci has not seen or has no run for answers `404 unseen-pull`. Try accepts no draft settings and is limited to one request per repository per 30 seconds; each request writes one `editor_audit` row (`try`, `["pull:<n>"]`, `ok` or a refusal) and never a key value. Neither preview nor try is available to agent tokens.

**Deprecated `review_key_updates`.** `PUT /api/repos/{owner}/{repo}` still accepts the `review_key_updates` field for one release, with its existing effect of staging keys with a repository save. When it is non-empty the answer is `{"ok": true, "deprecated": ["review_key_updates"]}` and one warning names the repository and the key names, never a value. The field is refused from the next release; store review credentials through the secrets route `PUT /api/repos/{owner}/{repo}/secrets` with `scope: "review"` instead (the tab’s key dialog already does this).

After upgrading an existing worker, rebuild its review image with `scripts/build_review.sh` before the first review after updating; this release moves each model slot’s key to mergeCraft’s native credential binding, and the rebuilt image must match it.

Each provider in a trusted review roster needs its own review-scoped credential binding, using the provider's configured environment index or documented credential name. Credential changes apply to the next execution. A confirmed free-tier HTTP 429 rejection is recorded against its single pending request with zero charged tokens and can proceed to the next configured model with the same shared budget. Completed requests retain their usage; incomplete or ambiguous accounting still stops the review.

Which failures move on to the next model:

- A rate limit (HTTP 429) falls back only on the free model `opencode/deepseek-v4.1-flash-free`, and only when the rejected request is that session's only outstanding request. It is then recorded with zero charged tokens.
- The typed `provider.free-limit` and `provider.no-route` errors also fall back when the failing model is that free model.
- Any other error ends the review without trying the next model. That includes a 429 from any other model, paid or free, and a 429 that arrives while several requests are outstanding: both are incomplete accounting and stop the review.

When accounting stops a review, its run record names the cause after "Complete model usage unavailable", for example "Provider request failed; complete usage unavailable (HTTP 429)". Only fixed texts, the HTTP status code and the usage plugin's own counts are recorded, never the provider's response. "Usage arrived without a metered request" also gives two counts: how many times the usage plugin started and how many model requests it saw. No requests seen means the request hook never ran; more than one start means OpenCode reloaded the plugin or opened a second location. Reviews always use HTTP, even for a model OpenCode would send over a WebSocket, because the plugin meters HTTP requests.

A roster that starts with a free model sends the review content to that provider's free endpoint first: the diff, the source ranges the reviewer reads, and CI excerpts, for every enabled repository, private ones included. Free tiers often have different data-retention and training terms from paid API access. Check the provider's terms before putting a free model first for private repositories.

### Execution limits

Repository settings control per-workflow job parallelism and time limits; selected workflow files run sequentially. Execution settings control simultaneous runs, CPU/memory reservations, and retry budgets. Defaults adapt to detected capacity, and queued runs report when they cannot fit.

Failed runs are not retried automatically, and manual retries share the configured per-revision budget. An operator's **Cancel** is final for that PR revision until the operator retries it. Runs ended by the system are re-queued automatically as new runs without consuming the retry budget, at most 3 times per PR revision; the original run stays in history. This covers a PR that became a draft or was closed and later returns and a repository that was disabled and re-enabled (both shown as cancelled), and an execution worker that stopped, restarted, or crashed mid-run (shown as an error, or as a failure if a check had already failed). It also covers a Sysbox CI worker whose nested Docker died (below). These normally need no manual retry. Automatic re-queueing never bypasses the bot-PR approval gate: a system-ended run of a bot-authored PR is re-queued automatically only if an operator had started that revision or the repository allows automatic bot runs (`run_bot_prs`); otherwise a new held run awaits approval. This also applies after upgrading from a release that ran bot PRs automatically.

Sysbox up to 0.7.1 can lose a container's seccomp listener mid-run ([nestybox/sysbox#1046](https://github.com/nestybox/sysbox/issues/1046), fixed in 0.7.2). Docker inside that CI worker then fails every mount with `function not implemented`, while other containers keep working. my-ci reports such a run as an infrastructure error and re-queues it in a fresh container, within the same limit of 3. It does so only if every failed step printed that error for a mount or `openat2` and the worker's own Docker, asked by my-ci afterwards, fails the same way. Text in test output is never enough, and if any other step, workflow or the review failed, the run keeps its result and is not re-queued.

A workflow in which no job ran is reported as skipped and named in the run summary rather than counted as passed. If CI workflows are selected and none of them runs any job, the run ends blocked, even when the review passes. A run with neither a CI workflow nor a review to run also ends blocked.

### Updating from the dashboard

**Execution settings → my-ci version** shows the commit the running images were built from and the latest commit on `alexhawat/my-ci@main`. **Update to latest** does what you would otherwise do by hand. New runs pause, and active runs finish first; an update that has not started yet can be cancelled. Then the execution worker starts a short-lived helper container from its own image. The helper:

1. fast-forwards the deployment's git checkout to the upstream branch;
2. rebuilds the `app` and `worker` images with `LOCALCI_VERSION` set to the new commit;
3. recreates both services.

The dashboard is unavailable for about a minute. The new worker records the result and the helper's log, which the panel shows. Runs resume after the update, and also after a failed one.

The update needs:

- a Compose deployment from a git checkout, with every Compose file inside the project directory;
- an `origin` remote the host can fetch without a prompt;
- no uncommitted changes to tracked files. Untracked files such as `.env` and `runtime/` are left alone.

Git runs as the checkout's owner. The update fast-forwards only; a checkout with local commits is refused rather than merged. It rebuilds only the dashboard and execution worker images. When a release changes `Dockerfile.worker`, `Dockerfile.jobs` or the review build, rebuild those by hand as in the quick start; the release notes say when. Images built by hand show an unrecorded version until the first dashboard update, unless built with `--build-arg LOCALCI_VERSION=$(git rev-parse HEAD)`.

This release moves the pinned mergeCraft revision to one with hosted mode, so after updating run `bash scripts/build_review.sh` and then `docker compose --profile mergecraft up -d editor`. Until then the mergeCraft tab says the review image is older than the editor, and reviews keep running on the old image.

- `LOCALCI_UPDATE_REPO` and `LOCALCI_UPDATE_BRANCH` (optional): the repository whose latest commit is shown, default `alexhawat/my-ci`, and the branch to fetch from `origin`, default `main`.
- `LOCALCI_SELF_UPDATE=0` turns the button off.

### Agent access (API + MCP)

Optional **Manage → Settings → Agent access** exposes a versioned HTTP API at `/api/agent/v1` and an MCP server at `/agent/mcp` on the same tailnet origin as the dashboard. Access is **tailnet-only** (use `tailscale serve`, not Funnel) plus a **Bearer token** you create in the dashboard. Scopes are least-privilege (`read`, `write-config`, `write-runs`); a `read` token can also list merge lanes and their attempts and load a repository's review pipeline, a `write-config` token can save that pipeline through the tab's validation and revision check, and a `write-runs` token can ask for a lane promotion or the retry of a parked pull request. Tokens are hashed, audited, and revocable. Setup, threat model, and client JSON examples are in [docs/agent-access.md](docs/agent-access.md).

### Settings and the mergeCraft add-on

The **Settings** page holds the GitHub App described above and the optional integrations. mergeCraft review is an add-on: until it is added under **Settings → Integrations**, **Configure** shows no review options and the API refuses to turn review on. Installations that already review a repository with it keep it added. Removing it turns review off in every repository (queued runs keep their snapshot) and is refused while an enabled repository has nothing but review to run.

With the add-on on, a **mergeCraft** link appears after **Lanes**. It lists every repository with where its reviewers come from and the first problem that would block the next review, and opens the hosted editor in a sandboxed frame for one repository; every save and try is confirmed in my-ci's own dialog. [The mergeCraft tab](docs/mergecraft-tab.md) describes the list, the routed saves, keys, preview and try, and the four state messages. The editor is served under `/mergecraft/…`. It runs as the `editor` Compose service from the same `localci-review:1` image, under the `mergecraft` profile: as `mergecraft`, with a read-only root, all capabilities dropped, no network, no Docker socket, no data volume and no secret. Its Unix socket and per-start token live in the `editor-run` volume, which only the dashboard mounts (read-only); the dashboard proxies a fixed set of compute and static routes and adds the token. The dashboard starts first and mounts that volume read-only before any file exists in it, so Docker copies the editor image's `/run/editor` owner (`mergecraft`, mode 0750) into the volume when the editor starts; the dashboard image deliberately does not create `/run/editor`. Start the editor with `docker compose --profile mergecraft up -d editor`. The setup wizard, `myci doctor` and the dashboard's self-update helper start it when the add-on is on, and a failure to start it never fails setup or an update. **Turning the add-on on in Settings starts nothing**; the tab shows the state and that command when the service is not running.

From the mergeCraft tab, a dashboard user can publish an edited `.mergecraft/config.yaml` as a pull request. The tab first asks my-ci for its own diff of the file at the default branch tip and the edited text; on confirmation my-ci writes that one file on a new `my-ci/reviewers-<8>` branch, opens a pull request titled **Update the mergeCraft review pipeline**, and returns it. It never commits to the default branch, force-updates a branch, merges or deletes one, opens at most one pull request per repository per 30 seconds, and records the action (the path, the actor and `ok` or the refusal) without the text, the diff or the summary. The login needs **Contents: Read and write** and **Pull requests: Read and write**, or the `repo` scope for a classic token.

The worker asks GitHub for open PRs every 60 seconds and for new repositories every 10 minutes. **Check GitHub now**, in the header, asks right away, for example after creating a repository. Runs never depend on it.

### Workflow sources

A selected workflow can come from:

- `.github/workflows/` on the default branch, listed automatically;
- any other YAML file in the repository, added by its path (such as `ci/pipeline.yml`) under **Configure → Add a workflow from any YAML file**. Like files in `.github/workflows/`, it is read from each PR's base commit;
- a file you upload or YAML you paste there. It is stored on this worker as a local-only workflow named `local:<name>.yml`, never committed, and edited or deleted with **Edit local copy**. Deleting one also unselects it.

Every source must be a GitHub Actions workflow with an `on: pull_request` trigger. A file that is missing from a PR's base commit, or a local workflow deleted after it was selected, blocks that workflow's check with a message instead of running something else. Each workflow runs under its file name; when two selected workflows share a name, later ones get `-2`, `-3` and so on.

A PR's base commit is the current tip of its base branch, looked up on every poll. GitHub's `pull.base.sha` is not used: it stays where the branch stood when the PR was opened or retargeted. When the base branch advances, the PR's latest run is no longer current. A queued or running run for the old tip is cancelled, and a new run tests the merge into the new tip using that tip's workflow files. Results for an old tip are not reported to GitHub.

### Workflow overrides

**Repositories → Configure** includes a workflow editor. Saving creates a new local version that replaces the base-revision workflow file for that repository in later runs; the file must keep its `pull_request` trigger. Earlier versions stay viewable, each run records which version it used, and reverting returns to the file from the PR's base revision.

### Images

Base images are pinned by digest. The job image installs Chrome from Google's signed apt repository, authenticated by a pinned signing-key fingerprint; the Chrome version is not pinned by default (set the `CHROME_VERSION` build argument to pin one; such a pin builds only while Google's repository still serves that version). Alpine packages in the Docker-in-Docker worker image are not version-pinned. Runner images for the `ubuntu-22.04` and `ubuntu-20.04` labels are pulled by tag at run time; `ubuntu-latest` and `ubuntu-24.04` use the locally built job image. The optional hosted mergeCraft editor runs from the same `localci-review:1` image as review; it adds the `editor-run` volume (its socket and per-start token) and no other state.

## GitHub CI and merging

Choose **Pause PR** on a run’s **Overview** row or on the **Pull requests** tab to stop that PR’s queued and running work. Local CI and mergeCraft stay paused across new commits, activity on other PRs, and worker restarts. Choose **Resume PR** to let the worker evaluate the current revision again. Repositories can also [opt in to pausing GitHub Actions](docs/github-actions-pause.md).

PR references in the dashboard open the pull request on GitHub in a new tab. In Overview and Run history, choose **Created → Custom period** for a calendar day or inclusive range in your browser’s timezone. The PRs tab offers the same option under **Opened**.

Open **Columns** above any dashboard table to show or hide fields. Overview, Run history and PRs start with their full historical columns. **Compact** narrows these three tables to a shorter set. **Show all** adds every available field, and **Reset** restores that table’s defaults. Your browser remembers each table separately. On a phone, swipe across the table to see more columns.

Hover over a control, column or piece of text for its short hint and explanation. Keyboard focus also shows help on controls. On touch screens, tap **?** in the dashboard or dialog, then tap the item you want explained. Tap **?** again or press **Escape** to leave help.

On the **PRs** tab, a green **✓ Ready to merge** beside the title means GitHub reports a clean, mergeable head with at least one passing check. Other checks must have passed, skipped or finished neutral. Repositories running local CI also require a passing attempt for the current head and base. Watch-only PRs can qualify on their GitHub results alone. Hover or focus the indicator to read its reason. Choose **Filters & sorting → PR status → Ready to merge** to list qualifying pull requests.

The **PRs** view shows two results for each open pull request. **my-ci** is the run on your worker. **GitHub CI** is what GitHub reports for the PR's head commit: GitHub Actions check runs and commit statuses from other integrations, with a link to each. The `my-ci` result this service publishes, and the `local-ci` result it published before the rename, are left out of that column. GitHub CI is display only: it never starts, cancels or changes a local run. It is read with the worker's GitHub login (one GraphQL request per enabled or watched repository, cached for 20 seconds) and covers the 200 most recently updated open PRs of a repository and the first 100 checks of each.

**Merge** asks GitHub to merge the pull request as the worker's GitHub login, using the merge method you choose from those the repository allows. The request names the head commit shown in the dashboard, so GitHub refuses it if the PR has changed since. my-ci does not gate the button: the confirmation lists a local or GitHub result that is not green, and GitHub's branch protection, required checks and required reviews decide whether the merge is accepted. Draft PRs and PRs with merge conflicts cannot be merged from the dashboard. The login needs write access to the repository; anyone who can reach the dashboard can merge with it.

### Auto-merge

my-ci can merge labelled pull requests itself once they are green. It is off for every repository until you switch it on in **Repositories → Configure → Auto-merge**. Under **Auto-merge options**:

- **Label** marks a pull request for auto-merge (default `execution-files`).
- **Allowed path prefix** is optional. When set, every changed file, and a renamed file's old path, must sit under it. `execution_files` and `execution_files/` both mean the directory `execution_files/`. Empty allows any path.
- **Merge method**: merge commit (default), squash or rebase. The repository must allow it.
- **Delete the branch after merging** (default on). The branch is kept when it is the default branch, when another open pull request targets it, or when someone pushed to it after the merged commit.

The execution worker checks every repository with auto-merge on, and only that service does, so two processes never merge the same pull request. It checks every **Auto-merge interval** (Execution settings, default 60 seconds, 15–3600). On each pass it reads the repository's open pull requests from GitHub and merges one only when all of these hold:

1. It is not a draft. It comes from the same repository (not a fork) and targets the default branch.
2. It carries the configured label, and every changed file is under the allowed prefix when one is set.
3. Every check run and commit status on its head commit has finished as success, skipped or neutral, and at least one succeeded. A check that is queued, in progress, or has no conclusion or state counts as pending. With more than 100 checks on the head, the pass does not merge, because it cannot confirm them all.
4. For a repository that runs checks on this worker, the head also carries a `my-ci` result. my-ci's latest run of the pull request must be of exactly this head and the default branch's current tip, and must have passed. When my-ci reviews the repository, that run's mergeCraft review must have passed at the repository's current failure threshold or a stricter one.
5. GitHub reports it `MERGEABLE`. `UNKNOWN` means GitHub has not worked it out yet; the next pass tries again.

Each pass merges at most one pull request per repository. A merge moves the default branch, so the others are checked again against the new tip on the next pass. The merge names the head commit the pass checked (the API's `sha`), so GitHub refuses it if the pull request moved on. Afterwards my-ci reads the pull request back. It records a merge only when GitHub reports the pull request merged. A merge queue may accept the request and merge later, so that pull request stays open and is checked again on the next pass. Auto-merge only merges. It never approves, closes, comments on or reruns a pull request, and branch protection still applies.

Each decision is logged by the worker with the `auto-merge` tag (a merge with the `merge` tag), as `not merged: <reason>` or as the merge; an unchanged refusal is logged once. Find them under **Logs**. The repository card and its Configure dialog show the result of the last pass for each labelled pull request.

Auto-merge uses the GitHub login my-ci already reports with; it needs no new credential. That login needs write access to the repository: **Contents: Read and write** for a fine-grained token, or the `repo` scope for a classic token (what `gh auth login` grants by default). If it lacks that access, the dashboard shows which permission is missing, and no merge is attempted until it is granted on the worker host. my-ci does not change the login itself.

### Merge lanes

For [hourly Dependabot repair](docs/lanes.md#hourly-dependabot), choose **Repositories → Configure → Lanes → Add lane → Hourly Dependabot**. This option keeps each PR on its existing base. Agent fixes and automatic merging are separately configurable.

A standard lane is a per-repository rule that moves matching pull requests, for example every pull request from `dependabot[bot]` or every one labelled `refactor`, onto a staging branch such as `dep_test`. **A lane retargets pull requests:** the execution worker changes a matching pull request's base from the lane's target branch (by default the default branch) to the staging branch, creates the staging branch at the target's tip when it is missing, and records the pull request only after GitHub reads the new base back. Lanes work on watched-only repositories, never queue a run and never lift the hold on bot pull requests. The login my-ci uses needs **Contents** and **Pull requests: Read and write** (or the `repo` scope). Each routed pull request is then tracked as `waiting`, `red`, `fixing`, `green`, `parked`, `merged` or `released` with a reason, and a green one is merged into the staging branch at the head that was checked, one merge per lane per pass, counted only once GitHub reads it back as merged. Lanes do not support a merge queue on the staging branch yet. A lane's `green.ignore_checks` names checks it does not require. A red pull request is diagnosed: a failure the staging branch shares is reported as the staging branch's, interrupted (cancelled, timed-out) jobs are re-run and a branch behind the staging branch is updated, at most once each per head; a plain failure is never re-run. Re-runs need **Actions: Read and write** too. With `fix.enabled`, an agent in a container without GitHub credentials proposes a fix for a pull request red for its own change, or one pull request against the staging branch for a failure the staging branch causes; the worker computes the change itself, refuses it unless every guard rule holds (workflow files are denied by default), and pushes it as one non-forced commit, within per-attempt, per-pull-request and daily budgets. Keep fixing off until the live check in docs/lanes.md has been run once, and use a dedicated, provider-capped model key for it. With `promote.enabled`, every `promote.every_hours` (default 6) a lane whose staging branch is ahead of its target opens one promotion pull request from a frozen `promote/<staging>-<stamp>` snapshot branch to the target, gated without ignored checks, merged by my-ci only with `promote.auto_merge`, and afterwards brings the staging branch level with the target; **Promote now** is `POST /api/repos/{owner}/{repo}/lanes/{id}/promote`. **Lanes** in the main navigation shows each lane's rule, its routed pull requests by state with their reasons and diagnosis, their re-runs, branch updates and fix attempts, my-ci's own fix pull requests against the staging branch, an open promotion, when the next one is due and why a paused lane was paused, and lets you pause or resume a lane, promote now, retry a parked pull request or release one; these are requests the worker applies at its next pass. Lane rules are edited in **Repositories → Configure → Lanes**. Rules, permissions, a walk-through and the API are in [docs/lanes.md](docs/lanes.md).

### Watching a repository

**Repositories → Configure → Watch** shows a repository's open and closed PRs and their GitHub CI on the **PRs** page without running anything locally: no runs are queued, nothing new is posted to GitHub, and it needs no workflow or credential. The repository stays disabled, so **Retry** and bulk reruns refuse it; **Merge** still works. Watching a repository that ran checks here cancels its active runs, as disabling does. Choose **Backup CI** to watch PRs and run local checks when the hosted workflow fails to start. Choose **Run local checks** for immediate local scheduling.

## Review behavior

Review configuration comes from the trusted base revision. PR-authored mergeCraft/OpenCode configuration and nested `AGENTS.md`/`CLAUDE.md` instructions are removed from the review workspace. The patch given to the reviewer is the exact bytes `git diff` produced between the PR's merge base and head. Shell execution, pushes, approvals, and auto-merge are disabled. Missing credentials, incomplete reviews, timeouts, provider failures, and invalid terminal evidence cannot produce a clean review.

Each review has a fixed USD 5 provider budget and a per-repository timeout of at most 50 minutes (the default). Model calls use your configured provider and its charges/limits. CI and review use separate containers and credential namespaces, but host-root-equivalent PR code can defeat that separation. Findings below the configured severity threshold remain visible without failing an otherwise completed review; execution failures and blocking findings still fail closed.

`scripts/build_review.sh` builds the review image for `linux/amd64` or `linux/arm64` from mergeCraft source `367adc9618feb1d19d307cda87d6316a64ad2a46` and applies and tests the local compatibility patches. For `linux/amd64` it starts from the published mergeCraft image, pinned by digest. Before building, the script runs a digest-pinned Cosign verifier and requires a signature from the upstream main-branch release workflow at the pinned commit. That image is published for `linux/amd64` only, so for `linux/arm64` the script first builds the same revision from the public mergeCraft repository and uses the result as the base. No private registry authentication or provider credential is required.

The script uses the Docker server's platform by default, honors `DOCKER_DEFAULT_PLATFORM`, and lets `REVIEW_PLATFORM` take precedence for an explicit cross-build. A build for the Docker server's own architecture is tagged `localci-review:1`, the tag `compose.yaml` runs. A cross-build is tagged `localci-review:1-<arch>` instead, so it cannot replace the image the worker uses. Set `REVIEW_IMAGE` to choose the tag yourself.

The build reads the editor contract number from the verified base image (`mergecraft friend --hosted --print-contract`, offline as the review user), writes it to the image as `org.my-ci.editor-contract`, and checks after the build that the new image answers the same number. The `editor` Compose service runs from this image, so the tab can tell a review image without hosted mode from one that is merely not started.

TruffleHog and OSV-Scanner are checksum-verified for the target architecture when they are downloaded. Semgrep is pinned by package version only, without a hash. Each image bakes its own analyzer cache; do not share that cache between architectures. The build verifies the warmed analyzers offline as the review user. The jobs image and the deployment prerequisites above still require x86-64.

Native per-step budget enforcement charges streamed usage once while numeric telemetry retains the final in-flight response. A run-scoped plugin journals numeric cumulative usage for primary and compaction requests; monotonic deltas use upstream enforcement, and normal CLI primary events are reconciled rather than charged twice. Missing, incomplete, decreasing, or mismatched accounting stops the review. Journal request IDs include a process-unique prefix for safe session resumption, and no prompt, response, source, or credential content is journaled. Evidence schemas 1.13.0, 1.19.0, 1.21.0, 1.23.0, and 1.24.0 remain bound to the recorded reviewer revision and digest. Schema 1.24.0 separates an unfinished review's draft notes from its findings: my-ci reports a non-empty `draft_notes` list as one diagnostic with its count and says "The review stopped before it reached a result; these notes are unverified and are not findings." The notes' text is not shown, they enter no finding count, threshold, GitHub annotation or lane-fix input, and a `draft_notes` value that is not a list is ignored.

The confined `read_batch` tool returns up to eight related source or authoritative-diff ranges per model turn. Batches contain at most 24,000 UTF-8 source bytes and 1,000 source lines, and final metadata plus source is validated below 40,000 bytes and 1,100 physical lines before coverage is credited. `@diff` reads the authoritative complete diff; repository paths use the existing Git guards for tracked HEAD files, and absolute paths are limited to guarded Git exports. Native file reads are disabled in the local reviewer. Only complete returned lines count as read, truncation includes a continuation, and budget notices precede source. Shell, approval, coverage, and completion policies remain unchanged.

A reviewer that repeats itself is told, then stopped. From the third identical tool call, or the third time findings are sent for verification with no verdict recorded, the result ends with a note to finish. At the sixth the review stops as inconclusive and the run record names the tool. Counts restart after a context compaction. Agent configuration files stay out of the review working tree, but the verifier now says that such a file is in the reviewed commit instead of telling the judge to drop every finding about it.

Automatic foreground compaction retains recent context and all unresolved findings, evidence, unread ranges, and verification requirements. Summary calls and cached input count toward the same operator ceiling. Full source remains available for targeted rereads.

Metadata SELECTs reopen their SQLite connection and retry only transient `SQLITE_PROTOCOL` WAL-lock races up to four times with bounded backoff. Other database failures and exhausted retries still fail; mutations are never replayed.

### Reviews a CI workflow runs

A repository can review inside a CI workflow instead, through mergeCraft's OpenAI Agents SDK integration, with only the model key as a CI secret and no GitHub token. Such a workflow uploads its report as the artifact `mergecraft-agents-sdk-review`: one `mergecraft-agents-sdk-review.json` at its root, schema `mergecraft.agents-sdk-review.v1` (defined by mergeCraft's `mergecraft.agents_sdk.report`). With **Publish the mergeCraft review a CI workflow reports** ticked in the repository's settings and mergeCraft review off, my-ci reads that artifact once the run ends and posts it as the run's native COMMENT review, in place of the "mergeCraft: skipped" message: outcome, model, tokens, reviewed and omitted files, every finding with its severity, location and suggested fix, the findings mergeCraft's guardrails dropped, and the summary. The CI comment links to it.

The artifact comes from a job that runs PR code, so my-ci treats it as untrusted. It reads one artifact of at most 4 MB and a report of at most 2 MB, skips symlinks, requires the schema and the run's head commit, keeps at most 100 findings, redacts configured credentials and common key shapes, and renders every field as literal text. The message says it is the workflow's claim, not a my-ci review. A missing, duplicated or invalid report is published as "no report", never as a clean review. CI's own pass or fail still comes from the workflow's exit status.

## Logs, artifacts, and retention

The dashboard provides structured output, raw output, redacted log export, failure excerpts, run metadata, resource usage, and retained artifacts. The closed-PR view shows only the 200 most recently updated closed PRs per repository. Raw log writing stops after 8 MB. Published run rows, events, resource samples, logs, and artifacts are deleted after 14 days; compact usage totals retain 90 days. PR comments contain bounded excerpts rather than complete logs. Known credential values are redacted from logs and PR comments, together with their base64, JSON-escaped, and URL-encoded forms on a best-effort basis: base64 that a tool wraps across lines is redacted line by line, but a few characters at the very edge of an encoding can remain when the block is interrupted by another job's output or a log flush. CI artifacts are copied without redaction.

## Backup and recovery

Before upgrading, stop writers and keep a verified copy of the old data volume and matching images. Schema 15 separates credential encryption from agent authentication. On first startup, the controller re-encrypts stored credentials in a transaction. Existing agent tokens upgrade on successful use. Revoked tokens stay revoked. Never run old services against migrated data. Roll back by restoring the matching pre-upgrade snapshot and images together.

### Create an encrypted backup

Use an independent Fernet key. Keep it outside both the data volume and backup directory, with a separate recovery copy. Losing the key makes the archive unusable. For example, with the project dependencies installed, set `BACKUP_KEY` to a new absolute path in a private directory outside the checkout and generate the key once. The exclusive create prevents accidental overwrite.

```sh
umask 077
uv run --frozen python -c 'import sys; from cryptography.fernet import Fernet; open(sys.argv[1], "xb").write(Fernet.generate_key())' "${BACKUP_KEY:?}"
```

Set `BACKUP_KEY` to the absolute path of the private key file and `BACKUP_DIR` to an existing, dedicated off-volume directory. On Linux, grant the app identity (UID 10002) read access to the mode 0600 key and write access to the directory. The destination filesystem must support file locking, hard links and directory sync. Use a separate directory for each installation and backup key.

```sh
docker compose run --rm --no-deps -T \
  -v "${BACKUP_KEY:?}:/run/backup.key:ro" -v "${BACKUP_DIR:?}:/archive" \
  app python /app/backup.py --key-file /run/backup.key --destination /archive --keep 7
```

The command prints the completed archive path. It reads a consistent SQLite snapshot without migrating the source. It encrypts the database and `encryption.key` together, verifies the archive, then publishes it with mode 0600. It keeps seven encrypted backups by default. Without a destination it uses `/data/backups` on the same volume. Missing keys or damaged history block creation. Preserve suspect files separately and investigate before retrying. Allow room for a temporary database and several in-memory copies of the compressed archive. Logs, artifacts and the host GitHub token are separate.

### Rehearse recovery

Set `ARCHIVE` to the printed filename alone and `RESTORE_DIR` to an existing private staging directory writable by UID 10002. The child directory `restored` must not exist.

```sh
docker compose run --rm --no-deps -T \
  -v "${BACKUP_KEY:?}:/run/backup.key:ro" -v "${BACKUP_DIR:?}:/archive:ro" \
  -v "${RESTORE_DIR:?}:/stage" app python /app/backup.py \
  --key-file /run/backup.key --restore "/archive/${ARCHIVE:?}" --destination /stage/restored
```

For a trusted pre-upgrade plaintext archive only, replace `--key-file /run/backup.key --restore` with `--restore-trusted-legacy` and omit the backup key mount. Legacy archives are unauthenticated and never rotated automatically. Protect them until encrypted recovery is verified.

Test the restored database and key in isolation. For recovery, stop all services, preserve the current volume, and copy the restored pair to a clean volume with no old SQLite sidecars. Restore the matching configuration and `runtime/github-token` or rerun `login.sh`. Start runtime-init before the dashboard and worker, then check login, settings and queue state before reopening access.

## Development

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run pyright
node --check localci/static/app.js
node --test tests/test_history.mjs tests/test_selection.mjs tests/test_render.mjs
```

Tests use temporary databases, synthetic workflow fixtures, and mocked GitHub endpoints. They do not require real repository credentials or paid model calls. Docker smoke scripts create local fixture repositories and should be run only in a suitable disposable Docker environment.

See [TESTING.md](TESTING.md) for validation guidance and [SECURITY.md](SECURITY.md) before deployment.

## CI and review of this repository

Every pull request runs `CI` and `CodeQL`, and pull requests from branches in this repository are reviewed by [mergeCraft](https://github.com/alexhawat/mergeCraft) with Claude Sonnet 5.5 and an optional OpenAI Agents SDK backup on GitHub Actions. Who can push, merge and trigger reviews, and the one-time settings that back it up, are in [docs/repository-security.md](docs/repository-security.md).

## License

MIT. See [LICENSE](LICENSE).
