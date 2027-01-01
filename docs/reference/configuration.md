# Operator settings

[Back to the operator guide](../../README.md)

## Configuration

- `LOCALCI_URL`: exact external dashboard origin, without a trailing slash.
- `LOCALCI_HOST_LABEL`: generic display name for the worker.
- `LOCALCI_TAILSCALE_LOGIN`: required by stock Compose and enforced whenever set, including with dashboard login.
- `LOCALCI_NESTED_DNS` (optional): comma-separated DNS server IP addresses, passed as the nested Docker daemon's `--dns`, so they apply to every container that daemon starts, including all CI job steps. When it is unset, steps of jobs without `services:` use the worker's own resolver; containers on the nested daemon's user-defined networks (jobs that declare `services:`, `docker compose`, `docker network create`) resolve through its embedded resolver, which forwards to the worker's resolver; only containers on its default bridge (plain `docker run`, `docker build`) fall back to public DNS. Set it if such containers must resolve internal names or public DNS is unreachable.

- `LOCALCI_NESTED_BIP` and `LOCALCI_NESTED_ADDRESS_POOL` (optional): the nested Docker daemon's `--bip` (an IPv4 address with prefix) and `--default-address-pool` base (an IPv4 network of /24 or larger, split into /24 networks). When unset, the nested daemon uses Docker's default bridge range. Set both to ranges unused on the host and its networks when the host's Docker daemon sends container DNS to a resolver on the host's own `docker0` (its `daemon.json` `"dns"` set to the `docker0` address): the nested `docker0` otherwise takes that same address, the worker's lookups reach its own bridge, and every image pull inside CI fails with `lookup … on 127.0.0.11:53: server misbehaving`.
- `LOCALCI_WORKER_RUNTIME` (optional): `privileged` (default) runs CI workers as `--privileged` Docker-in-Docker; `sysbox-runc` runs them as [Sysbox](https://github.com/nestybox/sysbox) system containers, which the host must have installed and registered as a Docker runtime. Sysbox workers run in a user namespace without `--privileged`. `docker cp` cannot write into them, so the controller streams files with tar instead. Use Sysbox 0.7.2 or later: earlier versions can break a worker's Docker mid-run. [SECURITY.md](../../SECURITY.md) says what this does and does not change.
- `LOCALCI_JOB_STORAGE` (optional): `disk` (default) or `hybrid`; see [Hybrid job storage](#hybrid-job-storage). Any other value stops the worker at start, as do invalid values of the next two.
- `LOCALCI_JOB_MEMORY_GB` (optional): with `hybrid`, how much memory each run's Docker volumes may use, a whole number from `1` to `64`, default `4`. It is added to the run's memory limit.
- `LOCALCI_CPU_OVERCOMMIT` (optional): how far the CPU limits of simultaneous runs may exceed the host's CPUs, from `1` (default, not at all) to `4`. CPU limits are ceilings, not reservations: with `2`, a host with 32 CPUs accepts 10 runs of 6 CPUs, which share the CPUs when all are busy. It works with either storage mode.
- `LOCALCI_FAILURE_MEMORY_DAYS` (optional): how many days the worker keeps [failure records](operations.md#failure-records) and review summaries, default `365`. Use a whole number from `30` to `1095`, or `0` to record nothing and delete what is stored when the worker starts, so that the dashboard, agents and lane fixes find nothing either. Any other value stops the worker at start. It does not change the 14-day retention of runs, logs and artifacts.

These are read from `.env`. The following are internal container paths and image names. `compose.yaml` sets only `LOCALCI_REVIEW_IMAGE`; the others use the defaults built into the code, so they matter only when running the services outside Compose:

- `LOCALCI_DATA`: data directory, default `/data`. Per-repository bare git mirrors for run checkouts live under `<LOCALCI_DATA>/mirrors/`.
- `LOCALCI_GIT_MIRRORS` (optional): `0`/`false` disables bare mirrors and restores a full-network `git clone --no-checkout` per run; enabled by default. Set it in the Compose environment and recreate the worker for the change to take effect across all repositories.
- `LOCALCI_TOKEN_FILE`: GitHub token file, default `/run/secrets/github-token`.
- `LOCALCI_WORKER_IMAGE`: disposable CI worker image, default `localci-worker:1`. Set this alongside `LOCALCI_WORKER_RUNTIME` to select a custom Sysbox-compatible image and runtime pair.
- `LOCALCI_REVIEW_IMAGE`: review image. Compose sets `localci-review:1`; outside Compose it is required when review is enabled.

`LOCALCI_SMOKE_GH_AUTH=1` is required to run `smoke.py` and `smoke_artifacts.py`; see [TESTING.md](../../TESTING.md).

### Optional dashboard login

Off by default. When `MYCI_AUTH_ENABLED` is true, the dashboard and API require a signed session cookie. Stock Compose requires `LOCALCI_TAILSCALE_LOGIN`. When this variable is set, both a valid session and the matching `Tailscale-User-Login` header are required (defense in depth). `/healthz`, `/static/*`, and `/auth/*` stay open without a session. Agent HTTP/MCP access still uses Bearer tokens.

- `MYCI_AUTH_ENABLED`: turn dashboard login on.
- `MYCI_SESSION_SECRET`: required when auth is on; signs session cookies.
- `MYCI_SESSION_MAX_AGE` (optional): session lifetime in seconds, default `604800` (seven days).
- `MYCI_SECURE_COOKIES` (optional): force `Secure` cookies; defaults to on when `LOCALCI_URL` uses HTTPS.
- `MYCI_GITHUB_CLIENT_ID` and `MYCI_GITHUB_CLIENT_SECRET`: GitHub OAuth app credentials for “Sign in with GitHub”. Set the callback URL to `{LOCALCI_URL}/auth/github/callback`.
- `MYCI_GITHUB_ALLOWLIST` (required when GitHub OAuth credentials are set): comma-separated numeric GitHub account IDs such as `id:42` or active membership in `org:ORG_NAME`. Each grant gives full dashboard access. Bare logins prevent startup.
- `MYCI_LOCAL_AUTH_ENABLED`: enable the email/password form.
- `MYCI_SIGNUP_ENABLED` (optional): allow self-registration when `MYCI_LOCAL_AUTH_ENABLED` is also on, default off.
- `MYCI_SIGNUP_ALLOWLIST` (required when signup is on): comma-separated single mailboxes or exact domain rules. Each verified signup receives full administrator access. Prefer individual addresses. See [examples](../../.env.example).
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

### Skip CI for matching diffs

Set `ci.skipWhenOnly` and optional per-workflow rules in the trusted base branch's
`.mergecraft/config.yaml`. my-ci evaluates the pull-request diff before running
each selected workflow.

- `ci.skipWhenOnly`: when every changed path matches one of the listed globs, every
  selected workflow is reported as **skipped by policy** (successful for the run) and
  `act` is not invoked.
- `ci.workflows.<workflow-path>.paths`: skip that workflow when **no** changed path
  matches any listed glob (useful when several workflows are selected).
- `ci.workflows.<workflow-path>.skipWhenOnly`: skip only that workflow when every
  changed path matches its globs.

If the diff cannot be read, the policy or workflow files changed, or the pull request
carries the `my-ci:full-ci` label, my-ci runs full CI instead of skipping. A manual
retry with `force_full_ci=true` on `POST /api/runs/{id}/retry` does the same.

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

### Optional per-repository dependency cache

Repository settings include **Reuse dependency caches between CI runs** (`dependency_cache_enabled`, off by default). When enabled, my-ci stores cache data under `<LOCALCI_DATA>/caches/<repo_slug>/` on the worker data volume and never shares that tree across repositories.

The slug is `v2-` followed by the SHA-256 hex digest of the exact `owner/repo` name, including the slash. Upgrading from the old `owner__repo` layout starts a fresh cache. Two repositories could share the same old path, so my-ci leaves those directories untouched when mounting, reporting sizes and clearing caches. To reclaim that space, stop all workers and remove only the obsolete cache directories after checking their contents.

Each run uses one of two tiers:

- **trusted** — pull requests whose head branch is in the same repository (the same rule as scheduling same-repo PRs).
- **untrusted** — fork pull requests, so untrusted PR code cannot write into the trusted cache.

Within a tier, my-ci wires:

- **actions/cache** through act's built-in cache server (`--cache-server-path` on a persistent directory in the worker).
- **uv**, **pip**, **npm** / **pnpm**, **Playwright**, and **Go** module/build caches through bind mounts and the usual tool environment variables (`UV_CACHE_DIR`, `PIP_CACHE_DIR`, `npm_config_cache`, `npm_config_store_dir`, `PLAYWRIGHT_BROWSERS_PATH`, `GOMODCACHE`, `GOCACHE`).

Queued runs keep their repository snapshot; enable the setting and retry to use it. **Clear cache** on the Configure dialog, `DELETE /api/repos/{owner}/{repo}/dependency-cache`, or `python -m localci.dependency_cache purge owner/repo` removes that repository's cache data. From the dashboard and the API, the worker clears it within about a minute, once no run of the repository is in progress. There is no size limit. `GET …/dependency-cache` reports whether caching is enabled and the on-disk size.

PR code in CI still has host-root-equivalent access when nested Docker runs privileged; treat cache reuse as a performance optimization for repositories you trust, not a sandbox boundary.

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

Reviews run without network access, and the worker sends their model requests. It serves OpenAI, Anthropic, Google, OpenCode Go and Mistral (`openai/`, `anthropic/`, `google/`, `opencode-go/` and `mistral/` models), each only at that provider's own endpoint. For OpenCode Go it calls the OpenAI-format endpoint, so Go models that need the Anthropic or Google format are refused. It passes on OpenCode's session ID and identifies itself as `my-ci-review/1.0`, as Go asks of clients. Mistral needs an entry under `providers` in the base configuration with `label: mistral`, `harness: opencode`, `authKind: api_key`, its `envIndex` and `url: https://api.mistral.ai/v1`, no top-level `harness`, and its key stored as `LLM_PROVIDER_<envIndex>_API_KEY`; otherwise its models count as unserved. In a review that uses the base configuration's models, a model from any other provider is dropped from the chain and named in the run log, and the review is blocked when none is left. In a reviewer pipeline set in my-ci, such a model blocks the review. OpenCode Go and Mistral are for reviews only: fixes need a price per token and use the first three.

Each provider in a trusted review roster needs its own review-scoped credential binding, using the provider's configured environment index or documented credential name. Credential changes apply to the next execution. A confirmed free-tier HTTP 429 rejection is recorded against its single pending request with zero charged tokens and can proceed to the next configured model with the same shared budget. Completed requests retain their usage; incomplete or ambiguous accounting still stops the review.

Which failures move on to the next model:

- A rate limit (HTTP 429) falls back only on the free model `opencode/deepseek-v4.1-flash-free`, and only when the rejected request is that session's only outstanding request. It is then recorded with zero charged tokens.
- The typed `provider.free-limit` and `provider.no-route` errors also fall back when the failing model is that free model.
- Mistral's usage reports are advisory, so a 429 from a `mistral/` model does not stop the review. OpenCode retries the request several times, and the review then moves on to the next model.
- Any other error ends the review without trying the next model. That includes a 429 from any model not named above, paid or free, and a 429 that arrives while several requests are outstanding: both are incomplete accounting and stop the review.

When accounting stops a review, its run record names the cause after "Complete model usage unavailable", for example "Provider request failed; complete usage unavailable (HTTP 429)". Only fixed texts, the HTTP status code and the usage plugin's own counts are recorded, never the provider's response. "Usage arrived without a metered request" also gives two counts: how many times the usage plugin started and how many model requests it saw. No requests seen means the request hook never ran; more than one start means OpenCode reloaded the plugin or opened a second location. Reviews always use HTTP, even for a model OpenCode would send over a WebSocket, because the plugin meters HTTP requests.

A roster that starts with a free model sends the review content to that provider's free endpoint first: the diff, the source ranges the reviewer reads, and CI excerpts, for every enabled repository, private ones included. Free tiers often have different data-retention and training terms from paid API access. Check the provider's terms before putting a free model first for private repositories.

### Execution limits

Repository settings control per-workflow job parallelism and time limits; selected workflow files run sequentially. Execution settings control simultaneous runs, CPU/memory reservations, and retry budgets. Defaults adapt to detected capacity, and queued runs report when they cannot fit.

Failed runs are not retried automatically, and manual retries share the configured per-revision budget. An operator's **Cancel** is final for that PR revision until the operator retries it. Runs ended by the system are re-queued automatically as new runs without consuming the retry budget, at most 3 times per PR revision; the original run stays in history. This covers a PR that became a draft or was closed and later returns and a repository that was disabled and re-enabled (both shown as cancelled), and an execution worker that stopped, restarted, or crashed mid-run (shown as an error, or as a failure if a check had already failed). It also covers a Sysbox CI worker whose nested Docker died (below). These normally need no manual retry. Automatic re-queueing never bypasses the bot-PR approval gate: a system-ended run of a bot-authored PR is re-queued automatically only if an operator had started that revision or the repository allows automatic bot runs (`run_bot_prs`); otherwise a new held run awaits approval. This also applies after upgrading from a release that ran bot PRs automatically.

Sysbox up to 0.7.1 can lose a container's seccomp listener mid-run ([nestybox/sysbox#1046](https://github.com/nestybox/sysbox/issues/1046), fixed in 0.7.2). Docker inside that CI worker then fails every mount with `function not implemented`, while other containers keep working. my-ci reports such a run as an infrastructure error and re-queues it in a fresh container, within the same limit of 3. It does so only if every failed step printed that error for a mount or `openat2` and the worker's own Docker, asked by my-ci afterwards, fails the same way. Text in test output is never enough, and if any other step, workflow or the review failed, the run keeps its result and is not re-queued.

A workflow in which no job ran is reported as skipped and named in the run summary rather than counted as passed. If CI workflows are selected and none of them runs any job, the run ends blocked, even when the review passes. A run with neither a CI workflow nor a review to run also ends blocked.

### Storage limits

`LOCALCI_STORAGE_POLICY=advisory` is the compatibility default. It leaves Docker
layers, job data, mirrors and enabled caches **unbounded**. The worker warns on
startup and checks the data volume before each claim, allowing 1 GiB per active
and incoming run above the existing 1 GiB floor. This check alone cannot protect
SQLite or detect a full daemon on another device. Use `LOCALCI_GIT_MIRRORS=0`
and leave dependency caching off to disable both optional stores.

`LOCALCI_STORAGE_POLICY=required` is an opt-in Linux configuration for a dedicated
worker and local Docker Engine with classic overlay2 on XFS with enforced project
quotas. It requires operator-provisioned storage. Docker Desktop, remote daemons,
containerd snapshotters, thin or sparse backing stores and other storage drivers
are unsupported. Validate on a disposable deployment before use. The existing
privileged runtime still grants host-root-equivalent access. Storage controls
cannot defend against a job that can alter the host or its mounts.

All sizes below are integer GiB (2³⁰ bytes), from 1 to 4096. Empty values select
the defaults. Invalid values stop startup. Filesystem ceilings include filesystem
overhead and apply to the whole mounted filesystem, not each repository.

| Worker variable | Default | Scope |
| --- | ---: | --- |
| `LOCALCI_SLOT_GIB` | 32 | Maximum size of each scratch filesystem, including checkout, review staging and nested Docker |
| `LOCALCI_LAYER_GIB` | 8 | Docker project quota for each of the CI and review writable layers |
| `LOCALCI_MIRRORS_GIB` | 16 | Combined mirror filesystem |
| `LOCALCI_CACHES_GIB` | 16 | Combined dependency cache filesystem, across repositories and trust tiers |

Provide one fully allocated, dedicated ext4 or XFS filesystem per simultaneous
run. A bind of an ordinary directory is insufficient. Each filesystem must exceed
1 GiB, have at least 90% free after cleanup and be distinct from all other job
filesystems, Docker and the data volume. Reserve `localci-work` and
`localci-nested` at each slot root exclusively for worker cleanup. Never mount
operator data there. Keep sources stable until all services have stopped.

For example, provision the indicated filesystems and an empty `localci-probe`
directory directly under the actual Docker root. Add these mounts in a local
Compose override, adjusting source paths for the host. The probe must be on the
same XFS filesystem as Docker's writable layers.

```yaml
services:
  worker:
    environment:
      LOCALCI_STORAGE_POLICY: required
    volumes:
      - /var/lib/docker/localci-probe:/localci-daemon:ro
      - /srv/ci/slot0:/localci-slots/0
      - /srv/ci/slot1:/localci-slots/1
      - /srv/ci/mirrors:/data/mirrors
      - /srv/ci/caches:/data/caches
  app:
    volumes:
      - /srv/ci/caches:/data/caches:ro
```

The cache mount on the app lets the dashboard report usage. Preserve existing
ownership and grant the dashboard UID read and traversal access where needed.
Omit optional mounts to disable persistence. Missing, invalid or low-space
optional stores cause network checkout or uncached execution for new runs.
Mirror locks still serialize updates. Repository and trust-tier isolation still
applies to caches. Drain before mounting over old data, which remains on disk.

For a small host use a single 12 GiB slot, `LOCALCI_SLOT_GIB=12`,
`LOCALCI_LAYER_GIB=4` and no optional mounts, provided the image archive and
workflow fit. For shared data and daemon storage the defaults reserve 18 GiB
per run plus a single 1 GiB floor. Two simultaneous runs need at least 37 GiB
free before either starts. On separate devices allow 17 GiB per run on Docker
(two layers and 1 GiB metadata slack) and 1 GiB per run on data, plus a floor
on each. Reservations conservatively retain the full charge until finalization.
Leave additional capacity for unrelated host writes, images, database growth
and backups. Limits on artifacts remain 256 MiB, 10,000 entries and 288 MiB
on the wire.

Both modes bind the slot's nested directory over the worker image's
`/var/lib/docker` volume in required deployments. Other anonymous image volumes
are refused. Required hybrid mode skips shared image volumes entirely, so no
clone or replacement can consume unreserved space. Each run loads its archive
on reserved storage. Hybrid still attempts the memory mount, with the same disk
boundary on low memory or mount failure. A full slot can fail its own job.

Per-device debug logs report bytes above reserve. Warnings below 10% headroom,
on refusal and on cleanup trouble repeat at most every five minutes per source,
with a recovery message. The exclusive worker checks Docker inventory at startup
and before reuse. Surviving labeled containers block further claims until removed.
Inspect the containers and free the affected device before retrying. Never delete
an active mount, lock, backup or slot marker. Use the dashboard to request a
cache purge, or drain and stop the worker before running
`python -m localci.dependency_cache purge owner/repo`. Remove a stale mirror only
with all users stopped. To change quotas or roll back, drain all runs, verify
container removal and backup integrity, stop the services, restore the previous
mounts and settings and recreate both services. Reverting to advisory removes
hard limits.

### Hybrid job storage

By default every run unpacks the job image into its own CI worker, which writes several gigabytes to the drive before the first step. With many simultaneous runs the drive is busy long before the CPUs are. `LOCALCI_JOB_STORAGE=hybrid` changes where a run's files go:

- The job image is unpacked once, into a Docker volume named `localci-job-image-…`. Each run gets a copy-on-write clone of it in seconds. A new job or worker image gets a new volume, and the old one is removed. The first run after that waits for the unpacking.
- The volumes of the worker's nested Docker, which hold workspaces and tool caches, are in memory, up to `LOCALCI_JOB_MEMORY_GB`. A job that needs more fails with "no space left on device"; raise the limit then.
- Container layers, and images that a job pulls or builds, stay on the drive.

Requirements: Docker's data directory on a filesystem with reflinks (Btrfs, or XFS created with `reflink=1`), and enough memory for every run's limit plus `LOCALCI_JOB_MEMORY_GB`. The dashboard's capacity table includes both. my-ci also waits for that much free host memory before it starts another run next to active ones.

When cloning fails, the run log says why, the run continues with `disk` storage, and my-ci tries hybrid storage again after 15 minutes. When the host is short of memory as a run starts, that run's volumes stay on the drive.

Raise **Simultaneous PR runs** in steps and compare run times: up to 16 are accepted if the limits fit. To go back, clear the setting and recreate the worker, then remove the image volumes with `docker volume ls -q --filter label=localci.job-image` and `docker volume rm`.

### Updating from the dashboard

**Execution settings → my-ci version** compares the running revision with the latest published stable GitHub release. Verify a current backup before updating. Confirm the full commit shown in the dialog. The server checks the repository, tag, source SHA, running revision and both GHCR image digests again before queuing. New runs pause while active runs finish. You can cancel until the helper starts.

Self-update requires the standard `compose.yaml`, optionally with the tracked `compose.lightweight.yaml` overlay, and the standard image names, a clean tracked checkout, public HTTPS Git and GHCR access, and for release updates a release produced by the protected release workflow. Missing release metadata disables the button. The detached helper uses the configured repository independently of the checkout remote. It checks the release tag against the confirmed commit, verifies both images by digest and revision, and requires a fast-forward with the same database schema version. Use the offline upgrade procedure for schema changes or custom Compose overlays.

The helper recreates the dashboard and worker with their runtime initializer, waits for both health checks and checks the running image IDs. The dashboard is temporarily unavailable. On failure it attempts to restore the previous checkout and running image IDs and repeats the health checks. If recovery fails, inspect the helper log and recover manually from your verified backup before resuming work. Self-update does not restore data or rebuild the CI worker, jobs or review images.

#### Updating from a branch

Select **Update from the latest commit on a branch** and choose `main` or `test`. The page then compares the running revision with the newest commit of that branch. The helper builds the dashboard and executor images on this host from the exact commit you confirmed, even if the branch gains commits while runs finish. Everything else works as for a release: runs pause, both services are checked and a failure restores the previous version.

- `test` holds changes that have not reached `main`. Anyone who can push to the chosen branch can run code with Docker access on this host at the next update, so follow a branch only in a repository you trust.
- The branches can diverge, so switching between them can leave out changes you were running. The helper refuses a commit with a different database schema version, and refuses to leave a running revision that is on neither upstream branch.
- Each update keeps its images as `localci-controller:<commit>` and `localci-executor:<commit>`. Remove the ones you no longer need with `docker image rm`.

#### After updating

For the optional hosted editor, rebuild older review images after updating. Run `bash scripts/build_review.sh` and then `docker compose --profile mergecraft up -d editor`. Until then the mergeCraft tab says the review image is older than the editor, and reviews keep running on the old image.

- `LOCALCI_UPDATE_REPO` selects a trusted GitHub repository, default `alexhawat/my-ci`. Its executor receives Docker access. The old `LOCALCI_UPDATE_BRANCH` setting has no effect.
- `LOCALCI_SELF_UPDATE=0` turns the button off.

### Agent access (API + MCP)

Optional **Manage → Settings → Agent access** exposes a versioned HTTP API at `/api/agent/v1` and an MCP server at `/agent/mcp` on the same tailnet origin as the dashboard. Access is **tailnet-only** (use `tailscale serve`, not Funnel) plus a **Bearer token** you create in the dashboard. Scopes are least-privilege (`read`, `write-config`, `write-runs`); a `read` token can also list merge lanes and their attempts and load a repository's review pipeline, a `write-config` token can save that pipeline through the tab's validation and revision check, and a `write-runs` token can ask for a lane promotion or the retry of a parked pull request. Tokens are hashed, audited, and revocable. Setup, threat model, and client JSON examples are in [docs/agent-access.md](../agent-access.md).

### Settings and the mergeCraft add-on

The **Settings** page holds the GitHub App described above and the optional integrations. mergeCraft review is an add-on: until it is added under **Settings → Integrations**, **Configure** shows no review options and the API refuses to turn review on. Installations that already review a repository with it keep it added. Removing it turns review off in every repository (queued runs keep their snapshot) and is refused while an enabled repository has nothing but review to run.

With the add-on on, a **mergeCraft** link appears after **Lanes**. It lists every repository with where its reviewers come from and the first problem that would block the next review, and opens the hosted editor in a sandboxed frame for one repository; every save and try is confirmed in my-ci's own dialog. [The mergeCraft tab](../mergecraft-tab.md) describes the list, the routed saves, keys, preview and try, and the four state messages. The editor is served under `/mergecraft/…`. It runs as the `editor` Compose service from the same `localci-review:1` image, under the `mergecraft` profile: as `mergecraft`, with a read-only root, all capabilities dropped, no network, no Docker socket, no data volume and no secret. Its Unix socket and per-start token live in the `editor-run` volume, which only the dashboard mounts (read-only); the dashboard proxies a fixed set of compute and static routes and adds the token. The dashboard starts first and mounts that volume read-only before any file exists in it, so Docker copies the editor image's `/run/editor` owner (`mergecraft`, mode 0750) into the volume when the editor starts; the dashboard image deliberately does not create `/run/editor`. Start the editor with `docker compose --profile mergecraft up -d editor`. The setup wizard, `myci doctor` and the dashboard's self-update helper start it when the add-on is on, and a failure to start it never fails setup or an update. **Turning the add-on on in Settings starts nothing**; the tab shows the state and that command when the service is not running.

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
