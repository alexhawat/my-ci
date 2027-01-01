# Running my-ci

[Back to the operator guide](../../README.md)

## Features

- Polls open, non-draft, same-repository pull requests.
- Offers a **Backup CI** repository mode that watches PRs and runs selected workflows locally when the hosted run stays missing, queued or unreachable. Configure the grace period per repository. [Backup CI setup and my-ci example](../backup-ci.md).
- Shows the checks and statuses GitHub itself reports for every open PR (GitHub Actions and other integrations) next to the local result, including draft and fork PRs that do not run locally.
- Watches a repository without running anything: **Watch** lists its PRs and their GitHub CI on the dashboard only.
- Merges a PR from the dashboard through GitHub, bound to the commit you reviewed.
- Optionally auto-merges labelled PRs per repository once every check, my-ci's own result and its review have passed (see [Auto-merge](merging.md#auto-merge)).
- Optionally collects matching PRs (by author or label) on a staging branch per repository, merges the green ones there and promotes the staging branch to the target on a schedule, also on watched-only repositories (see [Merge lanes](merging.md#merge-lanes)).
- Runs selected Linux GitHub Actions workflows with pinned `act` compatibility fixes, from `.github/workflows/`, any other YAML file in the repository, or a file you upload or paste.
- Supports matrices, parallel jobs, PostgreSQL services, browser tests, and artifacts.
- Runs optional mergeCraft AI review alongside CI. In Repositories → Configure → mergeCraft, enable **Run CI workflows only after mergeCraft passes** to gate new attempts. Under Workflows & limits, you can also require earlier selected workflows to pass before later workflows run.
- Opens a **mergeCraft** tab when the add-on is on: every repository with where its reviewers come from and the first blocker, and the hosted mergeCraft editor in a sandboxed frame. my-ci settings save at once; a base-config change opens one pull request. [The mergeCraft tab](../mergecraft-tab.md).
- Publishes commit statuses, bounded CI comments, and native review summaries.
- Encrypts locally configured credentials and redacts known values (and, on a best-effort basis, their common encodings) from logs and PR comments; CI artifacts are not redacted.
- Checks the public GitHub Status feed every five minutes. The dashboard links active incidents and flags matching observations on monitored repositories and open PRs. [Incident reporting](../github-status.md).
- Provides cancellation, bounded retries, history, logs, artifacts, analytics, and backups.
- Lets the operator replace a repository's workflow file with a versioned local override.
- Separates the dashboard from the execution service and its Docker socket.

This is not universal GitHub Actions compatibility. Windows and macOS jobs, reusable workflows, custom checkout/submodules/LFS, OIDC, deployment environments, and enabled CodeQL jobs require additional adapters and are rejected explicitly. Fork pull requests are visible but do not execute.

## Architecture

The FastAPI dashboard and execution worker share a versioned SQLite database and durable queue. Each run receives fresh outer containers. The run's privileged CI worker is on its own Docker bridge network, so the CI workers of concurrent runs cannot reach each other over the network. The run's review container is not attached to that network: it uses Docker's default bridge and needs only outbound access to the model provider, so PR code in the CI worker has no direct network path to it. CI jobs use a disposable inner Docker daemon; optional review runs in a separate container with separate credentials and artifact namespaces. The [fix agent](merging.md#merge-lanes) has no external network or provider secret. The worker relays inference over Docker stdio, checks edits and pushes accepted changes.

The dashboard has no Docker socket, but the execution worker has host Docker access and starts `--privileged` Docker-in-Docker workers (or, with `LOCALCI_WORKER_RUNTIME=sysbox-runc`, Sysbox system containers). Per-run networks are not a host boundary and do not change this: **PR code is effectively root on the host.** It can access the host data volume and every stored credential, regardless of which values a job references. Enable only repositories and contributors you would trust with host-root access.

Bot-authored PRs (GitHub user type `Bot` or a login ending in `[bot]`, such as Dependabot) do not run automatically. my-ci records a blocked run, "awaiting operator approval"; after reviewing the change, start it from the dashboard with **Retry latest PR** or **Run selected as new runs**. The approval applies to the exact revision of that held run: if the PR's head or base commit has changed since (the bot pushed, or the base branch moved), the retry is refused and the new revision's own held run must be reviewed and started. An approval counts as one attempt in the retry budget. A system-ended run of a bot-authored PR is re-queued automatically only if an operator had started that revision or the repository allows automatic bot runs; otherwise a new held run awaits approval (see [Execution limits](configuration.md#execution-limits)). The per-repository setting `run_bot_prs` (off by default) restores automatic runs for that repository and starts PRs that are currently held.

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

Open the configured dashboard URL, select **Manage → Repositories → Configure**, choose CI workflows, add any required variables and credentials, and explicitly enable the repository. Repositories start disabled. To see a repository's PRs and GitHub CI without running anything, choose **Watch** instead (see [Watching a repository](merging.md#watching-a-repository)). mergeCraft review appears in **Configure** once it is added under **Settings → Integrations**. The dashboard URL is included in public commit statuses and PR comments, so do not use a hostname you need to keep private.

## Logs

Open **Logs** in the main navigation to inspect dashboard and execution worker diagnostics, the latest retained update helper output, or a specific workflow run. Copy and Download include the full retained log for the selected source. Export all logs downloads a single file with the retained service, update, and workflow run output. The dashboard and worker each keep three rotating files of about 1 MiB in the data volume. Service diagnostics start accumulating after upgrading to a version with the Logs tab. Earlier container output is available through Docker while it is retained there.

The **Timeline** combines system events and workflow runs. Filter by level, tag, repository, PR number, run attempt, or merge SHA, and search message text and identifiers. A merge is numbered by its GitHub PR and includes the merge commit SHA when known. Run attempts are counted per PR revision. Use **Older events** to continue searching previous batches. The worker gradually indexes older raw-only run logs after upgrade. **Raw output** and exports can be used while indexing runs.

## Logs, artifacts, and retention

The dashboard provides structured output, raw output, redacted log export, failure excerpts, run metadata, resource usage, and retained artifacts. The closed-PR view shows only the 200 most recently updated closed PRs per repository. Raw log writing stops after 8 MB. Published run rows, events, resource samples, logs, and artifacts are deleted after 14 days; compact usage totals retain 90 days. PR comments contain bounded excerpts rather than complete logs. Known credential values are redacted from logs and PR comments, together with their base64, JSON-escaped, and URL-encoded forms on a best-effort basis: base64 that a tool wraps across lines is redacted line by line, but a few characters at the very edge of an encoding can remain when the block is interrupted by another job's output or a log flush. CI artifacts are copied without redaction.

### Failure records

The worker keeps a small record of each failure after its run is deleted. It writes one for every failing step of a run that ended in failure or error, one from the run's message when no step failed, and one for every finished lane attempt. A record holds:

- the repository, pull request, commit, workflow, job and step, or the lane attempt's failure class and check names;
- a signature, which is the same for two failures that differ only in times, ids, numbers and temporary paths, with the normalized error lines it was made from;
- the last 2,000 bytes of the failing output. For a lane attempt this is present only when a fix agent was started, because the job logs are on the host only then;
- how often the same commit failed the same way, and what later turned the pull request green: a re-run, a branch update, a fix agent's commit and its summary, or the commit someone pushed.

A review summary holds the verdict, the number of findings by severity and at most 100 finding fingerprints. It holds no message, path or evidence of a finding.

Records never copy the raw log file, the CI artifacts, a pull request's diff or the fix agent's own log. Known credential values are redacted before an excerpt is cut and stored, on the same best-effort basis as in logs. If a repository's credentials cannot be read, nothing is recorded for it. The text still comes from CI output that a pull request's author controls, so treat it as untrusted. Records are part of the database and of its [backups](#backup-and-recovery).

Records and review summaries are deleted after 365 days, counted from the last time the failure was seen. [`LOCALCI_FAILURE_MEMORY_DAYS`](configuration.md#configuration) changes that. `0` turns them off: nothing is recorded, and the worker deletes what is stored when it starts, so nothing shows, searches or uses a record any more. At most 20,000 of each are kept; the oldest unresolved records go first. Nothing else is normally kept longer because of them: runs, logs and artifacts still go after 14 days, and so do finished lane attempts that no open pull request, run or running attempt refers to. After the worker was stopped or could not reach GitHub for a long time, more runs and attempts can have reached that age than it can read at once. It then reads for up to about 20 seconds in each pass, and what is still unread, with the other runs or attempts of the same pull request, stays until a later pass has read it. If reading fails as a whole for a day, the cleanup no longer waits. An error while recording is logged with the `failure-memory` tag and never delays a run, a fix or the cleanup.

### Seen before

A failed run and a lane attempt show **Seen before**: up to five earlier failures of the same repository, each with the end of its output and what followed. The failure's own commit is left out. A run gets its record a short time after it ends; choose **Refresh attempt** to look again.

- **Same failure** has the same signature: the same step, or lane class and checks, with the same normalized error lines. These come first, resolved ones before unresolved ones. A lane record without output has only its class and check names to compare.
- **Similar text** shares words with this failure and may have nothing to do with it.

What turned the pull request green is one of these:

| Shown as | Meaning |
|---|---|
| Fixed by a pushed commit | A later commit of the pull request went green. my-ci does not know which part of it was the fix |
| Fixed by the lane's fix agent | The commit that a lane fix attempt pushed went green, with the agent's own summary |
| Fixed by a branch update | The commit that a lane made by updating the branch went green |
| Passed on a re-run of the same commit | Nothing changed, so the failure may be flaky |

A pull request that was merged by hand while its lane checks were red also counts as resolved, so read the change before you rely on it. The run of a record is linked while it is retained. The excerpt is untrusted CI output, shown as text and redacted again with the credentials stored now.

`GET /api/failure-memory` searches from a dashboard session, over all repositories unless `repo` names one. It takes `q` (free text), `repo`, `workflow`, `signature`, `outcome` (`resolved` or `unresolved`) and `limit` (1–10, default 5). Numbers, times, ids and temporary paths in `q` are ignored. Agents have [their own route and tool](../agent-access.md#failure-memory). If SQLite has no FTS5, only failures with the same signature are found and the answer says so.

To delete a repository's records and review summaries, open **Repositories → Configure → Delete failure records**. The worker deletes them at its next pass, also when failure records are turned off, and does not record the runs it has already read again. Failures that happen later are recorded as before, and [backups](#backup-and-recovery) keep what they hold.

### Measuring the search for precedents

A lane can give its fix agent [precedents](../lanes.md#what-an-attempt-does): fixed failures of the same repository that look like the one it works on. `localci.failure_eval` measures whether the search finds the right ones. It uses no model and only reads the database. Run it in the worker's container, where `LOCALCI_DATA` points at the data volume:

1. `python -m localci.failure_eval --replay --out /data/replay.jsonl` writes the newest 100 failures that a commit fixed (`--limit` changes that), one JSON object per line, oldest first. Each has the first ten records that were fixed before it. The file holds redacted CI output: keep it on the host and delete it afterwards. An existing file is never replaced. A repository whose credentials cannot be read is left out.
2. In each line, replace `"relevant": null` with the list of `record_id`s that are the same failure with a fix that applies, or with `[]` when none is. You may add a record the search did not find. Lines left at `null` are not counted. A pull request merged by hand while red is no fix, even when its record says so.
3. `python -m localci.failure_eval --score /data/replay.jsonl` prints the report.

| Field | Meaning |
|---|---|
| `recall_at_1`, `recall_at_3`, `recall_at_5` | The share of a failure's labelled records among its first 1, 3 or 5 results. An attempt gets at most 3 |
| `ndcg_at_10`, `mrr` | How near the top the labelled records are; 1 is best |
| `false_precedent_rate` | The share of failures without a labelled record that would still get a precedent |
| `attached`, `attached_irrelevant` | How many precedents all attempts together would get, and how many of those are not labelled |
| `misses`, `vocabulary_misses` | Labelled records outside the first five results, and those of them that share fewer than two words with the failure |
| `text_share` | The share of the words from which a text match counts |

Label at least 30 failures. Set `precedents` to `on` only when `recall_at_3` is at least 0.70 and `false_precedent_rate` at most 0.20.

**The rule does not depend on how many records there are.** A text match counts when the two failures share [at least half of their weighed words](../lanes.md#precedents). On four sets of synthetic failures, with up to 10,000 unrelated generated records added:

| Set | Recall@3, none added | Recall@3, most added | False precedent rate, none added | False precedent rate, highest with records added |
|---|---|---|---|---|
| [First set](../../tests/fixtures/failure-memory/eval-set.jsonl) | 1.00 | 1.00 | 0.07 | 0.07 |
| [Held out 1](../../tests/fixtures/failure-memory/held-out-1.jsonl) | 0.92 | 0.92 | 0.04 | 0.04 |
| [Held out 2](../../tests/fixtures/failure-memory/held-out-2.jsonl) | 0.90 | 0.90 | 0.00 | 0.00 |
| [Held out 3](../../tests/fixtures/failure-memory/held-out-3.jsonl) | 0.80 | 0.74–0.82 | 0.15 | 0.10 |

The rule was chosen on the first three. Expect results nearer to the last one, and measure your own failures: real output is more varied than these sets. Two kinds of false precedent remain. Failures of one tool with little output besides its own phrases can look alike. So can two failures whose only recorded error line is the same general one: they have the same signature, and a signature match always counts. `--set tests/fixtures/failure-memory/eval-set.jsonl` prints the report for a synthetic set from a source checkout.

A sheet written before the word share was added has only scores. `--score` refuses it: write a new one.

## Backup and recovery

Before upgrading, stop writers and keep a verified copy of the old data volume and matching images. Schema 15 separates credential encryption from agent authentication. On first startup, the controller re-encrypts stored credentials in a transaction. Existing agent tokens upgrade on successful use. Revoked tokens stay revoked. Never run old services against migrated data. Roll back by restoring the matching pre-upgrade snapshot and images together.

### Verify the upgrade path

For schema 17, Store names the automatic copy after the incoming version
plus one. A direct upgrade from 15 creates `localci.pre-v16.sqlite` containing
15. From 16 it creates `localci.pre-v17.sqlite` containing 16. Fresh installs
and restarts at the current version create neither. Store skips any existing
copy, even an empty file. Never rename it or assume it is current.

Block traffic and new jobs, drain running jobs, stop worker and app, and
ensure runtime-init and any other writers are stopped. Inventory the checkout,
Compose inputs, volume ownership, keys and both image IDs. Save the complete
offline volume separately from the encrypted database archive below.
In isolation check `PRAGMA user_version` against the previous checkout's
`SCHEMA_VERSION`, require `PRAGMA integrity_check` to return `ok`, and verify
a recent known row and owner-only snapshot permissions (0600). Reject an
unverified copy. Restore the independent archive into a new directory and
test login and credential access with the corresponding older code and key.
Keep outbound integrations disabled. Stop the upgrade if this fails.

On failure isolate the failed volume and repeat the [release recovery steps](../releases.md#upgrade-and-recovery).
Recover the complete prior state together and reconcile any later writes
before reopening access. Never downgrade a live database.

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
