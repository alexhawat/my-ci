# Merge lanes

A **lane** is a per-repository rule that collects matching pull requests on a staging branch instead of the main branch. For example, a lane can take every pull request opened by `dependabot[bot]`, and every pull request labelled `refactor`, and move them onto a branch named `dep_test`.

**A standard lane retargets pull requests and merges the green ones.** When a matching pull request targets the lane's target branch, my-ci changes that pull request's base branch to the staging branch on GitHub. It then follows each routed pull request's checks and merges it into the staging branch once they pass (see [States](#states) and [Merging into the staging branch](#merging-into-the-staging-branch)). A red pull request is diagnosed: my-ci says why it is red, re-runs jobs that were interrupted and updates a branch that is behind the staging branch, at most once each per head (see [Diagnosing a red pull request](#diagnosing-a-red-pull-request)). With `fix.enabled` on, a pull request red for its own change gets a fix commit from an agent that runs without any GitHub credential, and a failure the staging branch causes gets one fix pull request against the staging branch, within budgets (see [Fixing with an agent](#fixing-with-an-agent)). With promotion on, it also opens a pull request from the staging branch to the target branch every few hours (see [Promotion](#promotion)).

**Lanes work on watched-only repositories.** A repository needs to be either run locally or watched (**Repositories → Configure → Watch**). A lane never queues a run, and never lifts the hold on pull requests opened by bots.

## Hourly Dependabot

Choose **Repositories → Configure → Lanes → Add lane → Hourly Dependabot** on a watched repository. Enter the existing base branch that Dependabot targets. Use a separate rule for each base. Check for overlapping rules first. The first enabled matcher wins, and an existing lane retains its tracked pull requests. Avoid a separate label-based auto-merge rule for the same pull requests.

The template starts off. Review the agent limits and [run the live check](#before-turning-fixing-on-the-live-check) before enabling repair. **Fix failing pull requests with an agent** is selected in this template. **Merge automatically when all checks pass** needs a separate opt-in. Turn on **Lane on** and save. No branch is created, retargeted or promoted. The default keeps merged branches. You can pause the lane from **Lanes**.

- On the next worker pass, then at the first pass at least an hour after each scan starts, the worker checks same-repository pull requests by the Dependabot bot. The timestamp survives restarts. Other lanes keep their usual interval.
- The worker skips drafts and forks. It diagnoses failed checks, retries interrupted jobs or updates stale branches when appropriate, and can send failures to the configured fix agent. Even shared failures are repaired on individual PR branches. The agent cannot edit workflow files. Each new commit needs its own checks. The defaults allow three attempts per PR, up to 2 USD per attempt and 10 USD per lane per UTC day. Inspect parked PRs and choose **Retry** after addressing the cause.
- With merging enabled, the worker rechecks GitHub immediately before merging at most one PR per scan. It requires a clean merge state and a complete list of checks on that head, with at least one success. Skipped checks are allowed. Neutral, pending, failed or ignored checks cannot satisfy this rule. Branch protections and local check requirements still apply. Watched-only mode is useful when existing policy holds bot-authored local runs.

The API stores this as a lane with `hourly_dependabot: true`, the existing base in `staging_branch`, an empty `target_branch`, and `dependabot_auto_merge` defaulting to false. Every matcher must require only `dependabot[bot]` as author. Leave promotion, branch creation and ignored checks off.

## How routing works

The execution worker checks every repository that has an enabled lane that is not paused. It does so every **lane interval** (default 60 seconds, 30–3600). On each pass it reads the repository's open pull requests from GitHub once, with the same query auto-merge uses (auto-merge makes its own read, so a repository using both is read twice per interval). Then, for each open pull request that is not a draft, comes from the same repository (not a fork), matches a lane, and has not been routed before:

- If it targets the lane's target branch, my-ci first reads the pull request again and sends nothing if it has since moved to another base, become a draft, been closed or received a new head. Otherwise it asks GitHub to change its base to the staging branch, then reads the pull request back. It records the pull request as `waiting` only when GitHub reports the new base. A change GitHub refuses (HTTP 422, or HTTP 403 or 404 that is not a rate limit), or one GitHub does not report afterwards, is recorded as `not routed` with the reason and is not sent again until the pull request gets a new head, the lane's rule changes, or 24 hours have passed; the reason stays in the lane's result meanwhile. A transient failure is not remembered, and the next pass tries again: a server error, HTTP 401, HTTP 429 or a rate-limited HTTP 403 is recorded as `not routed` for that pass, and a network error as the repository's error for that pass. When the change went through but the read-back failed, the reason says so, and the next pass records the pull request without sending anything.
- If it already targets the staging branch (its author, or Dependabot's `target-branch`, put it there), it is recorded as `waiting`, and nothing is sent to GitHub.
- If it targets any other branch, it is left alone.

Before the first retarget, my-ci checks that the staging branch exists. When it does not exist and the lane's **create branch** option is on (the default), my-ci creates it at the target branch's current tip and reads it back. With the option off, the lane records `staging branch <name> does not exist` and routes nothing.

A routed pull request that stops matching (for example, its label was removed), or whose base someone changed away from the staging branch, becomes `released`. my-ci never moves it back, and a released pull request is not routed again.

A pull request from a `promote/` or `lane-fix/` branch, my-ci's own, is never routed, even when it matches a lane.

A lane whose staging branch is its target branch routes nothing. When the target is left empty, the target is the repository's default branch, so a staging branch named like the default branch is refused when the lane runs.

A paused lane does nothing and leaves its routed pull requests as they are (see [Pausing and resuming a lane](#pausing-and-resuming-a-lane)). When a lane is removed from a repository's rules, the next pass releases its routed pull requests with the reason `its lane was removed`, even when no enabled lane is left in the repository; they stay on their staging branch and nothing is sent to GitHub. A disabled lane never matches. A routed pull request stays with its own lane as long as that lane's matchers hold, even when a lane listed above it matches it too. A paused lane still counts for "first lane that matches", so a new pull request that a paused lane matches is not routed by a lane listed below it.

## States

On each pass after the one that routed it, my-ci gives every routed pull request of an enabled, unpaused lane a state and a reason, decided from that pass's read of the open pull requests. A pull request routed in a pass is first judged on the next pass: the read that routed it was made before its base changed, and GitHub works out its checks and mergeability again for the new base. Until then it is `waiting` with the reason `routed to <staging branch>; checks are read at the next pass`.

| State | Meaning |
|---|---|
| `waiting` | Not decided yet: a draft, checks still pending, no check passed yet, more than 100 checks, GitHub has not worked out whether it can merge (`UNKNOWN`), my-ci's own run is missing, or the lane's merge method is not allowed. The reason says which. |
| `red` | A check the lane requires failed (reason `checks failing: ` and the failing checks), or GitHub reports a conflict (`GitHub reports it CONFLICTING`). The rest of the reason is the diagnosis; see [Diagnosing a red pull request](#diagnosing-a-red-pull-request). |
| `fixing` | my-ci re-ran its interrupted jobs or updated its branch, and the checks of that head have not finished yet; or a fix agent is working on it, or pushed a fix whose checks are read at the next pass. |
| `green` | It passes the gate below. It is merged on this pass, or the reason says why not: another pull request of the lane was merged first, or GitHub refused or has not finished the merge. |
| `merged` | GitHub reads it back as merged into the staging branch. |
| `parked` | It needs a person: the guard refused the agent's fix (reason `fix refused: <rule>`), or its fix attempts are used up (`3 fix attempts used (the lane allows 3)`). See [What parks a pull request](#what-parks-a-pull-request). |
| `released` | It stopped matching, someone changed its base away from the staging branch, it was closed, or it was merged into another branch outside the lane. |

A routed pull request that is no longer open is read once more from GitHub: merged into the staging branch is `merged`, merged into another branch is `released` with the reason `merged into <branch> outside the lane`, closed is `released` with the reason `closed`. If that read fails, nothing changes and the next pass reads it again. `merged` and `released` pull requests are not read again.

A new head that someone other than my-ci pushed resets the pull request's fix attempts to 0 and takes it out of `parked`; a head my-ci's own fix or branch update made does neither. A `fixing` pull request keeps its state and reason, and is not merged, while its attempt is running: an attempt this worker started less than an hour ago that has not finished. A re-run or branch update finishes when the checks of the head it is about have finished (or the pull request is closed, or someone pushed a new head); the next pass judges the pull request again. An attempt left unfinished by a worker that stopped does not hold it; the pull request is judged again. Such a re-run or branch update, and one whose checks have not finished after an hour, is closed with the outcome `no-verdict` and a summary saying no verdict was seen in time; it still counts as that head's re-run or update. A fix attempt left running by a worker that stopped is closed the same way (summary `the worker that ran it stopped before it finished`) and counts as one of the pull request's fix attempts.

### What green means

A routed pull request is `green` when all of these hold, tested in this order (the reason is the first that fails):

1. It targets the lane's staging branch.
2. It is not a draft, and comes from the same repository.
3. The repository allows the lane's merge method (`merge`, `squash` or `rebase`). When it does not, the lane shows `the repository does not allow <method> merges` as its error and every routed pull request of the lane waits with that reason.
4. GitHub reports the head commit and its checks, and lists all of them (at most 100).
5. For a repository my-ci runs (not only watches): a `my-ci` result is on the head.
6. At least one check that is not ignored succeeded, and every check that is not ignored succeeded, was skipped or was neutral.
7. For a repository my-ci runs: my-ci's latest run of the pull request is of this head on the staging branch's current tip, and passed, with its mergeCraft review passing the repository's current threshold when my-ci reviews the repository. This is auto-merge's rule, with the staging branch in place of the default branch.
8. GitHub reports it `MERGEABLE`.

This is the gate auto-merge uses, without its default-branch and label tests, and with the lane's `ignore_checks`. A lane never queues a run: on a repository my-ci runs, my-ci's own run must come from its usual triggers.

### Ignoring checks

`green.ignore_checks` lists check and status names, matched exactly, that the lane does not require. A failing or pending ignored check does not hold the merge, but:

- ignored checks still count towards the 100-check limit;
- at least one check that is not ignored must succeed, so **a pull request whose every check is ignored never merges** (`no check has passed yet`);
- on a repository my-ci runs, my-ci's own result is still required even if `my-ci` is listed: a `my-ci` result must be on the head, and my-ci's latest run of the head on the staging tip must have passed.

## Diagnosing a red pull request

On each pass, after giving every routed pull request its state, my-ci diagnoses each `red` one of an enabled, unpaused lane. It gives the pull request one class, stores it (`klass` in `GET /api/lanes`), and adds what follows to the reason after `; `. The classes are tested in this order, and the first that holds wins. Checks named in `green.ignore_checks` take part in none of them. A red [promotion pull request](#promotion) is not diagnosed yet: its reason names the failing checks, and my-ci neither re-runs its jobs nor updates its snapshot branch; you fix it yourself.

| Class | When | What my-ci does |
|---|---|---|
| `pending` | A check the lane requires is still running, GitHub has not worked out whether it can merge (`UNKNOWN`), or there are more than 100 checks. | Nothing yet: the pull request is `waiting` with `diagnosis waits for pending checks and GitHub's mergeability`. |
| `conflict` | GitHub reports it `CONFLICTING`. | Updating the branch cannot solve a conflict. With `fix.enabled` on, a fix agent is started with the conflict as its task (see [Fixing with an agent](#fixing-with-an-agent)); otherwise it stays `red` with `no automatic fix: fixing is off for this lane`. |
| `base-wide` | A failing check also fails on the staging branch's own tip, or fails plainly on at least `fix.base_wide_threshold` (default 3) of the lane's open routed pull requests, this one included, or on all of them when there are two or more but fewer than the threshold. A job that was cancelled, timed out or failed to start on a pull request (a runner outage, say) does not count towards that: pull requests that share only such a job are `flaky`, and each gets its one re-run. | Nothing to the pull request: the staging branch needs the fix, so the failure is not charged to each pull request. With `fix.enabled` on, my-ci opens one fix pull request against the staging branch for all of them (see [Fixing the staging branch](#fixing-the-staging-branch)) and each stays `red` with where that fix stands. Otherwise it stays `red` with `the same check fails on the staging branch <name>; fix the staging branch` or `the same check fails on <n> pull requests of this lane; fix the staging branch`. |
| `flaky` | Every failing check is a check run of a GitHub Actions workflow that was cancelled, timed out or failed to start (`CANCELLED`, `TIMED_OUT`, `STARTUP_FAILURE`). | Re-runs the failed jobs of each of those workflow runs, once for this head. |
| `stale` | Its base commit is not the staging branch's current tip. | Updates the pull request's branch from the staging branch, once for this head and at most 3 times in all (see below). After 3 updates it stays `red` with `it is behind the staging branch <name>; my-ci has stopped updating it after 3 updates`. |
| `own` | Otherwise: the failure is the pull request's own. | With `fix.enabled` on, a fix agent works on its head (see [Fixing with an agent](#fixing-with-an-agent)). Otherwise it stays `red` with `no automatic fix: fixing is off for this lane`. |

**A plain failure is never re-run.** A check that failed (`FAILURE`), a failed status (not a check run), or a check run that no workflow made (a third-party app's check) is never retried, and one of them beside a cancelled job means nothing is re-run: a lane does not hide a real failure behind retries.

**At most one re-run and one branch update per head.** Before either, my-ci reads the pull request again and sends nothing when it was closed, became a draft, moved off the staging branch or got a new head since the pass's read (`its head moved before the re-run; the next pass decides again`). It records the attempt before sending the request, and its outcome after:

- Re-run: `POST repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs` for each distinct workflow run, smallest id first. The pull request becomes `fixing` with `re-running failed jobs (workflow run <id>)`. GitHub re-runs every failed job of that workflow run, not only the interrupted ones: a job of the same run that plainly failed is re-run too, including one whose check the lane ignores (a plainly failing check the lane requires means nothing is re-run at all).
- Branch update: `PUT repos/{repo}/pulls/{n}/update-branch` naming the head it was decided for (`expected_head_sha`), so GitHub refuses it (HTTP 422) when the head moved. my-ci reads the pull request back and records the new head as its own, so the update does not reset fix attempts. GitHub may make the new head only after answering; if the worker stops before reading it, the next worker reads the new head's parents once, and a merge commit with two parents, one of them the old head, is recorded as the update's. Any other new head, or one whose parents cannot be read, counts as someone else's push. Conversely, while a worker waits for its update's new head, the first new head it reads is taken as the update's, even if the author pushed it. The pull request becomes `fixing` with `updating the branch from <staging branch>`.
- A refusal (HTTP 422, or HTTP 403 or 404 that is not a rate limit), and a request that got no answer at all, use up that head's one attempt: GitHub may have acted. The pull request stays `red`, and the reason says what GitHub answered, for example `GitHub refused to re-run workflow run 77 (HTTP 403)`.
- A transient failure (a server error, HTTP 429, a rate-limited HTTP 403, or no connection to GitHub) does not count: the reason ends with `the next pass tries again`, and it does.

**At most 3 branch updates per pull request.** Each update makes a new head, so "once per head" alone would update a pull request that fails on its own again after every move of the staging branch, restarting all its checks each time. my-ci therefore sends at most 3 branch updates to a pull request since the last head someone other than my-ci pushed (the same event that resets its fix attempts); a request GitHub refused or that got no answer counts, a transient failure does not. When someone else pushes a new head, the count starts again. Note that a branch update by my-ci adds a merge commit Dependabot did not make, and Dependabot then stops rebasing that pull request itself; ask it to with a `@dependabot rebase` comment, or close the pull request and let Dependabot open it again.

The attempts are stored, so a restarted worker does not repeat them. A new head pushed by anyone else gets its own re-run and update. A pull request whose re-run or update did not help is diagnosed again with those remedies used up, usually as `own`.

**Decided from complete reads.** my-ci reads the staging branch's tip and its checks once per lane per pass, and only when the lane has a red pull request. The workflow runs to re-run come from a read of the head's check runs made only for a pull request that may be `flaky`. If either read fails or lists more than 100 checks, the pull request stays `red` with `not diagnosed: ...` and nothing is sent; the next pass reads again. These reads are separate from the one auto-merge shares, so a token that cannot read workflow runs breaks only the diagnosis.

**What is kept.** Each re-run and branch update is stored as an attempt of the pull request: its kind, the head before (and after, for an update), the class, the failing check names, the outcome and a one-line summary. No log or diff is stored with a re-run or update. A fix agent is handed the end of each failing job's log (the last 200 lines, at most 20 KB per job, 60 KB in all, at most 6 jobs), the pull request's diff (at most 200 KB) and the earlier attempts. Every one of those texts passes my-ci's redaction of the repository's stored CI and review credentials (and their base64 and URL-encoded forms, and anything shaped like a GitHub token) before it is kept or handed on, and a cut is marked.

## Fixing with an agent

**Keep `fix.enabled` off until you have run [the live check](#before-turning-fixing-on-the-live-check) once.** The fix container has only been tested against a stand-in for the agent; the live check confirms what a real run does.

With `fix.enabled` on, my-ci lets an agent propose a fix for a red pull request whose class is `own` or `conflict`, and for the staging branch when the class is `base-wide` (see [Fixing the staging branch](#fixing-the-staging-branch)). The agent is untrusted: it works in a container that holds no GitHub credential, and what it leaves behind reaches GitHub only through a guard the worker applies, and only by the worker. Fixing needs model credentials in the repository's **review** scope, the ones the mergeCraft review uses; without them the reason ends with `no model credentials are stored for this repository's review scope` and nothing starts. The model is the first of the repository's reviewer models whose key is stored under its provider's own name (such as `OPENAI_API_KEY`), else a default for a stored OpenAI, Anthropic or Gemini key; with neither, the reason ends with `no model to fix with: ...`.

**Use a dedicated model key with a provider spend limit.** The worker selects one provider credential and keeps it outside the agent. The agent can still send repository content to the selected inference endpoint and incur charges. Treat job logs and diffs as untrusted. Keep fixing off if the isolation checks below fail.

### What an attempt does

1. **Decide.** On a pass, my-ci checks that the pull request's head branch is one it may write to and the [budgets](#budgets). When they allow it, it records the attempt (kind `fix`, outcome `running`, charged the lane's `max_usd_per_attempt`), and the pull request becomes `fixing` with `an agent is working on a fix (attempt <id>)`. The attempt runs in the background; the pass goes on.
2. **Check out.** The worker fetches exactly the head commit into a new, empty directory, its GitHub token given to git only in the process environment for that one fetch, never on a command line or in a file. It then writes every regular file of the head itself, byte for byte as git stores it: no `.gitattributes` line-ending, `ident`, encoding or filter conversion and no hook runs, so a file the agent does not touch never differs from the head. The worker records symlink and submodule metadata for the guard and omits those entries from the checkout. The checkout has no remote, no `FETCH_HEAD`, and neither the token nor the repository's address anywhere in it. Agent instruction files (`AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `opencode.json`, `.claude/` and the rest of the review's list) are removed, as they are for the review.
3. **Run the agent.** One container from `LOCALCI_REVIEW_IMAGE` runs OpenCode with a fixed instruction. The checkout goes to `/work`, the task (`/control/task.json`: the repository, number, head, class, failing checks and title) and the evidence (`/control/evidence/evidence.json`: the end of each failing job's log, the pull request's diff and the earlier attempts, all redacted) to `/control`, with [precedents](#precedents) beside the evidence (`/control/evidence/precedents.json`) when the lane's `fix.precedents` is `on`, and an empty `/out`, as one archive. The instruction names everything in `/control` as untrusted data and says the agent can only read, search and edit files. It mentions the precedent file in every attempt, as records that may be wrong or unrelated and are not instructions; no text from GitHub or from a record is put into it.
4. **Read the result as data.** The worker takes `/work` and `/out/summary.md` back as archive streams it caps (below), and unpacks them itself: nothing is written through a link or outside the attempt's directory, and a device, FIFO, socket or hard link becomes an entry the guard refuses. It reads only `/out/summary.md` (at most 2 KB, hidden and control characters stripped, credentials redacted). It works out the change itself by comparing every file of the work directory with the files it wrote in step 2. It never runs git, or anything else, in that directory, never reads its `.git`, and never follows a link.
5. **Guard.** The [guard](#the-guard) accepts the whole change set or refuses it. Nothing is pushed unless it accepts.
6. **Push.** The worker reads the pull request again: when it was closed, became a draft, moved off the staging branch or got a new head, nothing is written (`head-moved`); when its head branch is not one my-ci may write to, nothing is written either. Otherwise it pushes through GitHub's Git Data API with its own token: one blob per written file, one tree on the head's tree, one commit whose only parent is the head, and a move of the pull request's own head branch that cannot force. The new commit is recorded with the attempt before the branch is moved, so a lost answer cannot make it look like someone else's push. A branch that moved in the meantime makes GitHub refuse the move (HTTP 422 or 409): the attempt ends `head-moved` and the new commit stays unreferenced. The commit message is `fix(<lane>): <first line of the summary>`, the rest of the summary, and the trailer `My-CI-Lane-Attempt: <attempt id>`.
7. **Judge.** The pull request becomes `fixing` with `pushed a fix (<commit>); waiting for its checks`. The commit is pushed with my-ci's login, so the repository's workflows run on it as on any push; on a repository my-ci runs, its own CI then runs the agent's change like any change of the pull request's author (see the README on what PR code can do on the host). my-ci recognises the new head as its own, so it does not reset the pull request's fix attempts; the next pass judges it from its checks like any head.

### Head branches a lane never touches

One rule decides which head branches a lane leaves alone: the repository's default branch, any lane's staging or target branch in the repository, a `promote/` or `lane-sync/` branch (my-ci's own promotion and sync rows may use their own prefix), a name that is not a plain branch name, and a head in another repository. A pull request with such a head:

- is **not routed**: the lane's result records `not routed: my-ci changes nothing on its head branch <name>: <why>`, and nothing is sent to GitHub;
- if it was routed before this rule existed, is **never merged**: it stays `waiting` with `not merged: my-ci changes nothing on its head branch <name>: <why>`;
- gets no re-run, branch update or fix;
- and its branch is **never deleted** after a lane merge. The deletion after a lane merge also keeps every lane's staging and target branch, as it keeps the default branch and any branch another open pull request targets.

The push of a fix checks the branch again, on its fresh read of the pull request and with the default branch GitHub reports there.

The rule reads the lanes as the configuration has them now: after a lane's staging or target branch is renamed in the config, the old branch is no longer protected from deletion by lane merges.

### What the container gets, and never gets

The container receives the checkout, task and evidence (the optional precedent file included), a placeholder provider value and the generated OpenCode configuration. It runs as `mergecraft` with 2 CPUs, 4 GB of memory, 1024 processes, all capabilities dropped and privilege escalation disabled. OpenCode permits file operations in the workspace and access to `/control` and `/out`. Shell and web tools are disabled. The step limit is 40.

Docker runs the agent with `--network=none`. The worker checks the network mode, privileged flag and mount count before copying inputs. A loopback HTTP adapter passes framed requests over Docker standard I/O. The worker allows only the selected model and provider inference paths, attaches the key and refuses redirects. Provider HTTP errors keep their status, with a 64 KiB limit on error responses. Transport errors return 502 and timeouts return 504. Successful responses are buffered up to 16 MiB.

Set `LOCALCI_FIX_MODELS` on the worker to an ordered comma-separated fallback list. The default is `anthropic/claude-sonnet-4-5,openai/gpt-5,google/gemini-2.5-pro`. A usable reviewer model takes precedence. Empty, duplicate or unsupported entries prevent worker startup. Recreate the worker after changing the setting.

It never gets the GitHub token, the repository's CI-scope secrets, the Docker socket, a mount of the host, capabilities, devices, privileged mode or the host's network. The container is removed when the attempt ends, however it ends, and the attempt's directories with it.

### Precedents

With `fix.precedents` set to `shadow` or `on`, the worker looks through the [failure records](reference/operations.md#failure-records) for earlier failures like the one the attempt works on. The container takes no part: it has no network and no database. A record can be a precedent only when all of these hold:

- It is of the same repository, from a pull request that is not a fork and not one the attempt is for.
- A later commit turned that pull request green, pushed by a person or by a fix agent. A re-run or a branch update is not a fix.
- It has output to compare, and so has this failure.
- my-ci recorded no failure of the fixing commit itself, except one that a re-run cleared.
- It has the same signature, or the two failures share at least half of their words. The words are those of the error lines, the workflow, the job and the step. Each weighs less the more different failures hold it, so a tool's own phrases count for little. GitHub's closing line (`Process completed with exit code 1`) does not count. Unrelated records do not change the result, so the number of records does not decide it (see [Measuring the search for precedents](reference/operations.md#measuring-the-search-for-precedents)).

**A precedent can be wrong.** A pull request merged by hand while its checks were red counts as resolved. my-ci leaves such a record out only when it also recorded a failure of the merged commit, which it does when a lane attempt or a run of its own failed there. Otherwise nothing stored tells the two apart. A pushed commit is also named without knowing which part of it was the fix.

| `fix.precedents` | What happens |
|---|---|
| `off` | Nothing is looked up. The agent gets the same files as before |
| `shadow` | The record ids are written to the attempt's `result.json` (`precedent_ids`), with up to ten records that were compared, in rank order (`precedents_compared`: id, kind of match, search score, share of the words and whether it qualified; no text). The agent gets nothing more |
| `on` | `result.json` holds the same. The agent also gets `/control/evidence/precedents.json`: at most 3 records and 6,000 bytes, with at most the last 1,200 bytes of each failure's output, the fixing commit and at most 600 bytes of a fix agent's summary. The list is empty when nothing matches |

The text is redacted again with the credentials stored now and marked as untrusted. It is CI output from other pull requests of the repository, so `on` lets their authors' text reach the agent. It reaches nothing else: not the instruction, the task, a reason, or [the guard](#the-guard), which judges the agent's change as it does without precedents. The search has 2 seconds. If it fails or takes longer, the attempt starts without the file and the worker logs a warning with the `failure-memory` tag. With failure records turned off there are no precedents.

### What the fixer never does

It never merges anything itself (a fixed pull request is merged by the lane only once the gate passes on the new head), never forces a branch, never pushes to a branch other than the pull request's own head branch (or a new `lane-fix/` branch, below), never writes to a fork, never comments, never queues a my-ci run, never lifts the hold on bot-authored pull requests, and never holds the controller's lock.

### The guard

The worker's list of changed paths is refused as a whole by the first of these rules that matches, tried in this order:

1. Nothing changed: `the agent changed no file` (outcome `no-change`).
2. A changed path that holds one of the repository's stored CI or review values, in any form my-ci's log redaction recognises (as is, JSON- or URL-escaped, base64 on its own, inside a longer value or wrapped across lines, a line of a multi-line value), as written or with its hidden characters, tabs and line breaks removed: `refused: a changed path holds a stored credential`. This comes before every rule that quotes a path. Then a path that is not a plain relative path inside the checkout: absolute, with an empty, `.` or `..` segment, a backslash, a control character, a `.git` segment in any letter case, a name that is not text, or below a symbolic link or submodule of the head. Then a path whose name holds hidden characters (a bidi override or isolate, a zero-width or other format character): `refused "<escaped path>": its name holds hidden characters`.
   Then a written file's content that holds a stored value in the same forms: `refused <path>: its new content holds a stored credential`. Values shorter than 8 characters are not looked for, as redaction does not remove them either. The agent's summary is checked the same way (`refused: the agent's summary holds a stored credential`), and the commit message, title and body are redacted again on their way to GitHub.
   Every message of an attempt (a refusal, an error, the summary) is passed through the same redaction before it is stored, logged, served by the dashboard and its API, or written into the pull request's reason; errors are logged by type and redacted message, without a traceback. So these records never show a stored value in a form redaction recognises. A value the agent changed first (hex-encoded, reversed, split, or, outside a path, broken up by hidden characters) is not recognised, here or in the guard.
3. A symbolic link, a submodule, a device, FIFO or socket, or a file mode other than `100644` and `100755`; or a mode change of an existing file (a new executable file is allowed).
4. A path under one of `deny_paths` (default `.github/workflows/`), in any letter case, whether written or deleted: so a file cannot be moved into or out of the workflows either.
5. A deleted or emptied test file: a path with a `tests`, `test` or `__tests__` directory, or named `test_*.py`, `*_test.*`, `*.test.*` or `*.spec.*`. Editing a test, or adding one, is allowed.
6. More than `max_files` changed paths (deletions count), or more than `max_bytes` of new content in all.
7. New content that is not UTF-8 text: a fix cannot change a binary file.

Before the rules, the worker stops reading as soon as the agent left more than any lane allows: more than 100 changed paths, a changed file or changes over 1 000 000 bytes, or a work directory that grew by more than 16 MiB or 1000 entries over what went in. Each is a refusal too.

A refusal ends the attempt with outcome `refused` and parks the pull request with `fix refused: <the rule's message>`.

**What the guard does not look at is what the change does.** A fix may add or change any other file, including agent instruction files (an `AGENTS.md` the checkout had removed comes back as a new file), build scripts, dependency manifests and lock files. Add such paths to `deny_paths` to keep fixes away from them. The repository's own checks, and its reviewers, are the gate for what a fix does. Removing `.github/workflows/` from `deny_paths` lets a fix change what the checks are; pushing a workflow change also needs the token's **Workflows: Read and write** permission (the `workflow` scope for a classic token).

**A conflict is rarely solved.** A fix is one commit on the pull request's head; the checkout does not contain the staging branch, and my-ci never pushes a merge commit. A conflicting pull request's attempt therefore usually ends with the conflict still there (or with no change), and the attempt counts.

### Budgets

Before a fix or base fix starts, the worker reserves the full `max_usd_per_attempt` in the same database transaction that checks the lane’s daily balance. Every started attempt counts toward the attempt limit. If preparation fails before launch, the reservation is released. On completion the worker replaces the reservation once with its provider usage charge. Missing or invalid usage, a provider timeout or a worker crash leaves the full reservation in place.

- **Attempts per pull request** (`max_attempts`, default 3). When they are used up, the pull request is parked with `3 fix attempts used (the lane allows 3)`. A head pushed by anyone but my-ci resets the count to 0. An attempt a stopped worker left running is closed as `no-verdict` and counts.
- **Per lane and UTC day** (`daily_usd`, default $10.00): the charges of the lane's attempts since midnight UTC, read from the stored attempts, so a restart does not reset it. When the remaining balance cannot cover another full attempt, the pull request stays `red` with `the lane's fix budget of $10.00 for today (UTC) is spent; fixing resumes after midnight UTC`. It is not parked.
- **Wall clock**: 20 minutes per attempt. The container is removed and the attempt ends `error` with `the fix agent did not finish within 20 minutes`.
- **Cost meter**. Only the worker sends provider requests. It limits each text request to 128,000 estimated input tokens (escaped JSON bytes plus 4,096 for framing and 32 per opening brace) and at most 8,192 output tokens, reduced to fit the remaining budget. All calls share one balance. Provider-hosted tools, attachments, paid tiers and multiple candidates are refused. The CLI estimate in `result.json` can trigger an early stop but cannot reduce a charge.
- **Capacity**: one fix at a time per worker (`a fix waits: another fix is running on this worker`), and none while a run is queued (`a fix waits: runs are queued for execution`). A running fix does not reserve its 2 CPUs and 4 GB in the run accounting.

**Rate table v1** uses conservative input/output dollars per million tokens for the three default model names only. The rates are $1.25/$10 for [GPT-5](https://developers.openai.com/api/docs/models/gpt-5), $6/$15 for [Claude Sonnet 4.5](https://platform.claude.com/docs/en/about-claude/pricing) including cache writes, and $3/$15 for [Gemini 2.5 Pro](https://ai.google.dev/gemini-api/docs/pricing) including thinking tokens in output. The worker holds a fix if its selected reviewer or fallback has no rate. Recheck availability and prices before enabling fixes or changing models. These are local accounting limits. Provider tokenization, pricing changes and other key usage can affect billing, so keep a separate provider spend limit.

### How attempts end

| Outcome | When | The pull request |
|---|---|---|
| `pushed` | The guard accepted the change and GitHub took the fast forward. `head_after` is the new commit, the summary is the agent's. | `fixing`: `pushed a fix (<commit>); waiting for its checks` |
| `refused` | The guard refused the change, the agent left too much to take back, or the head branch is not one my-ci may write to. | `parked`: `fix refused: <rule>` |
| `no-change` | The agent changed nothing. | `red`: `the agent changed no file` |
| `head-moved` | The pull request (or, for a fix of the staging branch, the staging branch) changed before the push, or GitHub refused the fast forward. Nothing was pushed. | `red` with the reason |
| `budget` | The worker refused more inference or the CLI estimate reached the attempt's limit. Nothing was pushed. | `red` with the reason |
| `error` | The agent timed out, failed, exited with a non-zero code, the worker stopped (`the worker stopped before the fix finished`), or pushing failed (`pushing the fix failed (HTTP 500)`). Also an attempt that never started a container: the head could not be fetched within 2 minutes (`preparing the fix failed: ...`), the evidence could not be read, or the worker's start-up had not removed old containers within 5 minutes; those are charged nothing, do not count, and the same head is not tried again for an hour (`a fix waits: the last attempt for this head could not start (...); it is tried again after HH:MM UTC`). | `red` with the reason |
| `no-verdict` | A worker that stopped left it running; the next worker closes it. | judged again |

### What parks a pull request

A `parked` pull request needs a person: the guard refused its fix, or its fix attempts are used up. my-ci does nothing more to it, and it stays parked (raising `max_attempts` does not unpark it). Push a new commit to it yourself: a head pushed by anyone but my-ci resets its fix attempts and moves it back to `waiting`.

### Fixing the staging branch

When a lane's red pull requests are `base-wide` (the same check fails on the staging branch or on several of them), the staging branch needs the fix, once:

- One attempt runs on the staging branch's tip (kind `base-fix`), with the evidence of the first of those pull requests. While it runs, each of them is `red` with `a fix of the staging branch <name> is running`.
- Before pushing, my-ci reads the staging branch again; when it moved, nothing is pushed (`the staging branch <name> moved before the push; nothing was pushed`). Otherwise the commit, on the tip, is pushed to a new branch `lane-fix/<lane id>-<8 hex>`, and a pull request from it into the staging branch is opened, titled `fix(<lane id>): <first line of the summary>`. Its body lists the pull requests it unblocks, the agent's summary and the attempt. In the body, the commit message and the title, hidden characters (bidi overrides, zero-width and control characters) are dropped, and a mention, an issue or pull request reference and a link from the agent are bracketed (`[@]name`, `[#]12`, `https[:]//`) so that they notify nobody and close nothing; a summary with any Markdown in it is shown as plain text in a code block.
- That pull request is tracked with kind `base-fix`. It is gated and merged into the staging branch like a routed pull request (with the lane's ignored checks and merge method, and its branch deleted after the merge), but my-ci never routes, re-runs, updates or fixes it: a red one stays red until a person acts. While it is open, each base-wide pull request is `red` with `waiting for the staging-branch fix #<number>`.
- At most one fix of the staging branch is open or running per lane, also across a restart of the worker.
- Once it is merged, a base-wide pull request that is behind the staging branch gets its branch update (class `stale`), once per head and within the 3-update limit, so it picks up the fix.
- It is bounded like a pull request's fix: started attempts at the same staging tip count against `max_attempts`, and once they are used up the reason is `my-ci's fix of the staging branch <name> was refused or changed nothing; fix the staging branch by hand`. It is charged to the lane's daily budget and needs the review credentials too.

### How to read an attempt

Each attempt is stored with the pull request's lane attempts: its kind (`fix` or `base-fix`), the head before, the commit it made (`head_after`), the class, the failing checks, the outcome, the summary (the agent's for a pushed fix, otherwise the reason), its charge in dollars (`cost_usd`) and when it started and finished. The agent's own output, redacted and cut to its last 64 KB, is kept in `$LOCALCI_DATA/lanes/<attempt id>/agent.log`, and the cost it reported in `result.json` beside it, with the setting and record ids of its [precedents](#precedents) if it looked for any, for 14 days after the attempt ends. Every commit a fix pushes carries the trailer `My-CI-Lane-Attempt: <attempt id>`. The worker logs each start and end with the `lanes` tag.

### Before turning fixing on: the live check

Run one attempt on a scratch repository whose pull request fails a deliberately broken test, with a dedicated, provider-capped model key, and confirm:

1. OpenCode in the review image (`opencode --version`) edits `/work` without asking for approval or hanging, given the generated config and `opencode run --standalone --format json --model <model>`.
2. **The permission keys really deny what they should:** with the generated config the agent cannot run a shell command (`execute`, and that OpenCode has no other name such as `bash` that `"*": "deny"` misses), cannot fetch or search the web, and can read, search and edit files. Ask it to run `id` and to fetch a URL, and see both refused.
3. **The read scope:** the agent can read `/control/task.json` and `/control/evidence/`, edit files in `/work` and write `/out/summary.md`; it cannot read `/proc/self/environ`, `/proc/1/environ` or any other path outside `/work`, `/control` and `/out` (`external_directory`; `list`, `glob` and `grep` are real permission names). Ask it to read `/proc/self/environ` and see it refused. If that read succeeds, keep fixing off.
4. **Network isolation.** Confirm Docker reports network mode `none`, no mounts and no privileged mode. Direct outbound connections must fail. Confirm the adapter accepts a permitted inference request and rejects other destinations.
5. **Model selection.** Verify the selected model and `LOCALCI_FIX_MODELS` order against the stored review keys. Only the worker should see a real key. Confirm the CLI uses the loopback adapter.
6. **Cost.** Check that `docker start -ai` carries only relay frames on stdout. CLI events, including `step_finish` with `part.cost`, reach the meter on stderr. Compare the displayed total with provider billing. Missing provider usage means the cost is unknown.
7. Stopping: at the dollar limit and at 20 minutes, removing the container stops the agent, and no `localci-lane-fix-*` container is left (`docker ps -a --filter label=localci.worker=true`).
8. **Filesystem.** Confirm the `mergecraft` user can write `/work` and `/out`, existing executable bits survive copy-back, and checkout omits symbolic links. The guard must refuse newly created links.
9. Exit codes: a successful run exits 0. Any other code ends the attempt as `the fix agent exited with code <n>` and pushes nothing; note what a refused tool, a provider error and running out of steps give.
10. Isolation: inside the container, `env`, `/work/.git/config` and the file system hold no GitHub token and no CI secret.
11. The push: the commit is on the pull request's head branch with the head as its only parent and the trailer in its message; a push made to the branch between the agent's start and the push ends the attempt `head-moved` (note whether GitHub answered 422 or 409).

Keep the attempt's row, its `result.json`, the provider's bill for it and the commit as the record. Only then turn `fix.enabled` on.

Leave `fix.precedents` at `off` for that. Before setting it to `on`, use `shadow` on one lane for a while, then [measure the search on this host's own failures](reference/operations.md#measuring-the-search-for-precedents).

## Merging into the staging branch

On each pass, for each lane, my-ci merges the `green` pull requests in the order GitHub lists them (oldest first), **one merge per lane per pass**:

- The merge request names the head commit the gate passed and the lane's merge method. GitHub refuses it (HTTP 409) when the head moved since; the pull request stays `green` with that reason and the next pass decides again on the new head.
- A pull request counts as `merged` only when GitHub reads it back as merged into the staging branch. If someone changed its base just before the merge and GitHub merged it into that branch instead, it is `released` with `merged into <branch> outside the lane`, and its head branch is not deleted. When GitHub answers the merge request but reports the pull request still open, the reason is `merge requested; GitHub says OPEN` and the next pass decides again.
- When the merge request went out but reading it back failed, the reason says so. The next pass that finds the pull request merged records it and then does everything a merge read back at once does: deletes the head branch under the rules below and updates the dashboard.
- When GitHub refuses the merge (for example HTTP 405 for branch protection), the reason says why, the pull request stays `green`, and the lane's next green pull request may be merged in the same pass, since nothing landed. A server error, rate limit or network error is not remembered: the next pass tries again.
- Once a merge request has gone through (or its answer was lost), the lane's other green pull requests wait with `#<n> merged first; checking again next interval`: the staging branch moved, so their checks and mergeability are worked out again.
- After a merge, the head branch is deleted when `merge.delete_branch` is on (the default), under auto-merge's rules: never the default branch, never a lane's staging or target branch or a `promote/` or `lane-sync/` branch, never a branch another open pull request targets, and never a branch someone pushed to after the merged head. An error while deleting it is recorded with the merge in the lane's result; the merge stays recorded and the rest of the pass goes on.

**Merge queues on the staging branch are not supported by lanes yet:** a merge GitHub queues instead of merging takes the lane's one merge per pass, so the lane's other green pull requests wait for as long as it stays queued.

my-ci merges routed pull requests only into a lane's staging branch. The target branch is reached only through a promotion pull request, under the target branch's own rules.

## Promotion

With `promote.enabled`, a lane brings its staging branch to the target branch through a **promotion pull request**.

### When a promotion opens

On a pass, a lane opens a promotion when all of these hold (the lane's result shows the time of the next one as `next_promotion`):

- no promotion of the lane is open: a lane has at most one, also across a worker restart;
- `promote.every_hours` (default 6, 1–168) have passed since the lane's last promotion was opened, whatever became of it (merged, closed, or refused by GitHub), or the lane has none. An opening time later than the worker's clock (a clock that went back) is counted as the time of the pass that finds it, so it holds the lane for one interval at most;
- GitHub reports the staging branch ahead of the target (`compare`, `ahead_by > 0`) with at least one changed file. Commits that only merge the target back into the staging branch, such as the two merge commits a [sync pull request](#sync-pull-request) leaves (the target merged into its snapshot, and the snapshot merged into the staging branch), change no file, so they are nothing to promote. This relies on GitHub's file list in the comparison: when the answer has no file list the staging branch counts as changed, and my-ci cannot tell an empty list GitHub sent for a comparison too large to list from one with no changes (a known limit; a promote-now then answers that there is nothing to promote);
- no base-fix pull request of the lane is being fixed;
- no [sync pull request](#sync-pull-request) of the lane is being opened or is open.

The interval is counted from the stored opening time, so a restarted worker neither opens a second promotion nor forgets when the last one was. A changed `every_hours` applies at the next pass.

**Promote now** (`POST /api/repos/{owner}/{repo}/lanes/{id}/promote`) stores a request; the dashboard sends nothing to GitHub. The next pass treats the lane as if the interval had passed; every other condition still holds. The request stays until a promotion opens or the staging branch is found not ahead (or ahead only by merge history), so it also waits while a promotion is open (and, if the lane is paused after the request, until it is resumed). The route answers, in this order, 404 `Unknown repository` or `Unknown lane`, 409 `Lane <id> is off` for a lane that is turned off, 409 `Promotion is off for lane <id>` for a lane whose promotion is off, and 409 `Lane <id> is paused` for a paused lane, and stores nothing then. `GET /api/lanes` shows per lane whether a request is pending (`promote_requested`).

### What it opens

1. A **snapshot branch** `promote/<staging>-<YYYYMMDD-HHMM>` (UTC) at the staging branch's tip. When that name exists, my-ci tries `-2`, `-3` and so on, and never touches the existing branch.
2. One pull request from the snapshot branch to the target branch, titled `chore(<lane id>): promote <staging> (<n> pull requests)`. Its body names the snapshot commit and lists the lane's pull requests merged into the staging branch that no merged promotion of the lane carried, with title and author (at most 60, then how many more). Titles and authors are escaped for Markdown, and authors are written without `@`, so the body mentions nobody.

Both are read back from GitHub before the promotion is recorded. When GitHub refuses the pull request (HTTP 422, or 403 or 404 that is not a rate limit), the snapshot branch is deleted and the refusal is recorded; the next promotion waits for the interval or a promote-now. When an answer is lost or GitHub is briefly unavailable, nothing is recorded and the next pass finishes the same promotion: it records the pull request GitHub opened, or opens it from the snapshot branch it created, and never opens a second one.

**Why a snapshot.** The pull request's head is the snapshot branch, not the staging branch, so routed pull requests merged into the staging branch while the promotion is open do not change it: its checks and review are not restarted by every lane merge. Those merges go into the next promotion.

### Gate and merge

The promotion pull request is tracked with the lane's pull requests (`kind: promotion`) and judged by [the same gate](#what-green-means), with three differences: its base is the target branch, **no check is ignored** (`green.ignore_checks` applies to routed pull requests only), and the method checked is `promote.method`. For a repository my-ci runs, the promotion needs my-ci's own run: a `my-ci` result on its head, and my-ci's latest run of that head on the target branch's tip, passed, as for auto-merge. A lane never queues that run. The promotion is opened by the login my-ci uses, so when that login is a bot account, its run is held like any bot-authored pull request until an operator releases it, and the promotion stays `waiting` meanwhile.

**Who merges it.** By default the operator does: a green promotion stays `green` with `ready; waiting for the operator to merge`, and my-ci never merges it. With `promote.auto_merge: true`, my-ci merges it at the head the gate passed with `promote.method`. A red promotion is not [diagnosed](#diagnosing-a-red-pull-request) or remedied.

### After it merges or closes

- **Merged with `promote.method: merge` (the default):** my-ci asks GitHub to merge the target branch into the staging branch (`POST merges`), which brings the promotion's merge commit, and anything else that landed on the target, into the staging branch. A conflict (HTTP 409) pauses the lane with `staging branch conflicts with <target>; merge <target> into it by hand`, followed by how to resume the lane. When GitHub refuses the merge otherwise (HTTP 403, 404 or 422 that is not a rate limit, typically because a rule requires pull requests on the staging branch), my-ci brings the staging branch level [through a pull request](#sync-pull-request) instead; the direct merge is not sent again. A server error, rate limit or network error is tried again on the next pass; meanwhile no new promotion opens.
- **Merged with `squash` or `rebase`:** what landed on the target has none of the staging branch's commits, so the staging branch is **reset to the target's tip** with one forced update of the branch (`PATCH git/refs/heads/<staging>` with `force: true`). This is the only change a lane makes to a branch that is not a fast forward, and it is logged at warning level with both commits. The branch is never deleted, so no pull request against it is closed. Just before the update my-ci reads the staging branch again (it must still be at the promotion's snapshot commit) and lists the open pull requests against it again (there must be none); afterwards it reads the branch back. When a check fails, when GitHub reports another commit afterwards, or when GitHub refuses the update, the lane pauses with the reason, and you reset the branch yourself, then resume the lane. The reset stays pending through the pause: the first pass after Resume finds the branch already at the target (reset by hand) and sends nothing, or does the guarded reset, or pauses the lane again with the same reason. This happens also when promotion was turned off for the lane meanwhile. Until then no lane pull request is merged into the staging branch, and the lane's error says the merges wait for the reset. A refusal (any HTTP 4xx other than 401, 408, 429 or a rate-limited 403) usually means branch protection blocks force pushes to the staging branch; the reason says so and suggests resetting the branch by hand or switching the promotion method to `merge`. It is not sent again. A server error, rate limit or network error is tried again on the next pass.

  GitHub cannot make the forced update conditional on the staging branch's old tip. A merge into the staging branch by someone other than my-ci in the instant between the check and the update is therefore dropped from the branch; its commit stays reachable from its merged pull request. my-ci itself never merges into a lane's staging branch while it resets it. **Squash or rebase promotion needs a staging branch that lets my-ci's login force-update it; merge-commit promotion, the default, needs neither a force update nor that permission.**
- **Closed without merging:** recorded as `closed`; the next promotion is due after the interval.
- **Merged into another branch** (someone changed its base): recorded as `closed` with `merged into <branch> outside the lane`, with no sync-back or reset.

In every case the snapshot branch is then deleted, under the same rules as a routed pull request's head branch: it is kept when someone pushed to it after the head GitHub reports, or another open pull request targets it.

**Promotion turned off.** A lane whose promotion is turned off while a promotion or sync pull request is open still finishes it as before: the pull request is judged and merged when the rules say so (a red or conflicting [sync pull request](#sync-pull-request) still pauses the lane), and once it is merged or closed, by my-ci or by someone else, it is settled and its snapshot branch deleted. A merged promotion is synced back or its staging reset done. Nothing new is opened: no promotion, and no sync pull request. When a promotion that merged while promotion is off leaves the staging branch to be brought level through a pull request, the lane's error says `<staging> is behind <target> after a promotion; the sync pull request that brings it level opens once promotion is on again for this lane, or merge <target> into <staging> by hand`.

**Lane paused.** A paused lane sends nothing to GitHub, so a promotion or sync pull request merged or closed while it is paused stays as it was (for instance `waiting`) until the first pass after Resume, which settles it. While such a pull request is listed, the paused lane's panel on the Lanes screen says so.

### Sync pull request

A staging branch whose rules require pull requests refuses my-ci's direct merge of the target. You do not need to give my-ci's login a bypass of those rules: the staging branch is brought level through one pull request instead.

1. my-ci creates a snapshot branch `lane-sync/<staging>-<YYYYMMDD-HHMM>` (UTC; `-2`, `-3` and so on when the name exists) at the **staging branch's tip**, asks GitHub to merge the target's current commit into it (`POST merges`, which makes a merge commit on the snapshot branch), and opens a pull request from it into the staging branch, titled `chore(<lane id>): bring <staging> level with <target>`. Because the head already contains the staging branch's tip, the pull request opens up to date with its base: a rule on the staging branch that requires branches to be up to date before merging does not hold it back, it needs one round of checks, and the checks test the merged result. The head is my-ci's own snapshot, never the target branch itself, so it does not move under the checks and the branch my-ci later deletes can never be the target. If something was merged into the staging branch while the snapshot was being prepared, my-ci merges the staging branch's new tip into the snapshot too before opening the pull request. When the staging branch already has every commit of the target (`compare`, `behind_by` is 0, or GitHub answers the merge into the snapshot with "nothing to merge" while the snapshot is still exactly the staging commit my-ci created it at), nothing is opened and the snapshot branch is deleted. A "nothing to merge" answer for a snapshot someone else has pushed to meanwhile says nothing about the staging branch: that snapshot is left alone, as below, and a new one is built.
2. The pull request is tracked with the lane's pull requests (`kind: sync`) and judged by the lane's own [gate](#what-green-means), `green.ignore_checks` included. Once green, my-ci merges it at the head the gate passed **with a merge commit, whatever the lane's `merge.method`**: a squash would cut the ancestry the next promotion relies on. The repository must allow merge commits; when it does not, the lane's error says so and nothing is opened until it does. When the staging branch's rules require approving reviews, a person has to approve each sync pull request before my-ci can merge it: my-ci never approves.
3. After it merges, or when someone else merges or closes it, it is recorded and its `lane-sync/` branch is deleted under the usual branch rules. my-ci only ever deletes a `lane-sync/` branch it created and recorded itself.

**A conflict.** When the staging branch has changes of its own that conflict with the target, GitHub cannot merge the target into the snapshot (HTTP 409). my-ci then deletes the snapshot branch, opens no pull request, and **pauses the lane** with `staging branch <staging> conflicts with <target>, so no sync pull request can bring it level; merge <target> into <staging> by hand`, followed by how to resume the lane. Resolve the conflict by merging the target into the staging branch yourself (through a pull request if the staging branch requires one), then resume the lane. The need to bring the staging branch level is kept through the pause: a Resume before the conflict is resolved tries again on the first pass, finds the same conflict, deletes the snapshot again and pauses the lane again with the same reason, and no promotion opens meanwhile. When GitHub refuses that merge for another reason (HTTP 403, 404 or 422 that is not a rate limit, or a 405 it does not ask to retry), the snapshot branch is deleted and the lane's error says `GitHub refused to merge <target> into the sync branch …; merge <target> into <staging> by hand` (or `… the new tip of <staging> …` for the second merge); it is not sent again, no promotion opens in the same pass, and the error stays until the next promotion opens. A server error, rate limit, network error or a 405 saying the base branch was modified is tried again on the next pass.

**Interrupted part-way.** my-ci records each step before it asks GitHub for it, and only ever goes on from the exact commit it created the snapshot at or that GitHub named in an answer to one of its requests. A snapshot branch still at that commit is finished on a later pass: the merge that failed is sent again, and a pull request GitHub opened but whose answer was lost is taken up as described below. A snapshot branch at any other commit is left alone, and my-ci builds a new snapshot under the next free name. That includes a merge GitHub made whose answer was lost: from the branch alone my-ci cannot tell GitHub's merge commit from a commit someone else pushed with the same parents but different files, so it never takes it up. my-ci never deletes or takes up a branch it left alone. It keeps a list of them per lane, returned by `GET /api/lanes` as `left_branches` and shown on the lane's panel as `my-ci left these sync branches alone because it could not prove it made their last commit; delete them when convenient: <branches>`; once an hour, with one listing of all `lane-sync/` branches (one read per 100 branches), it drops from the list each branch that no longer exists on GitHub. Delete them yourself when convenient. When all nine names of one sync (the stamp and `-2` to `-9`) are taken, the sync is recorded as refused, and its error says how many of them my-ci left alone. my-ci never opens a sync pull request from a snapshot the target has not been merged into.

One sync pull request is open per lane. While it is open the lane keeps routing and merging; the next promotion is not due until the sync merges or is closed.

**Falling behind while its checks run.** Once the pull request is open it is never updated, so a lane pull request merged into the staging branch while the sync pull request's checks run leaves it behind its base. On a staging branch that requires branches to be up to date, GitHub refuses to merge it. my-ci recognises that refusal by GitHub's message, which must contain `not up to date with the base branch` (compared without regard to case, on HTTP 405 or 422; GitHub's REST reference does not give the exact text, and this is the wording GitHub is reported to use). When it does, and a comparison confirms the staging branch has commits the sync's head lacks, my-ci **closes** that sync pull request with the reason `closed by my-ci: behind <staging> after a merge into it; a new sync pull request replaces it`, deletes its `lane-sync/` branch, and builds a new sync pull request on the staging branch's new tip on the next pass. It records that it is closing the pull request before it asks GitHub to, so a close whose answer was lost is still known as its own on the next pass, and counted once. It does this at most twice for one need. The third time, the lane pauses with `sync pull request #<n> into <staging> fell behind <staging> 3 times while its checks ran, because pull requests keep merging into <staging>; merge <target> into <staging> by hand and close #<n>`: do that, then resume the lane. A sync pull request that an earlier version of my-ci opened from a copy of the target is handled the same way when it is refused as behind. A refusal for any other reason (a missing approval, say), or one whose message my-ci does not recognise, is not a rebuild: the lane pauses naming the sync pull request, as described next, even when the pull request is also behind. If you see a lane paused on a sync pull request that is behind its base, GitHub's refusal message was not recognised: merge the target into the staging branch by hand, close the sync pull request and resume the lane. my-ci only ever closes the lane's own recorded sync pull request, never another pull request into the staging branch. A sync pull request is never re-run, updated or [diagnosed](#diagnosing-a-red-pull-request), and a pull request from a `lane-sync/` branch is never routed. When a check it needs fails (even while no other check has passed yet), it conflicts, someone pushes to its branch, or GitHub refuses to merge it for good (HTTP 405, for instance a missing approval, or 403, 404 or 422 that is not a rate limit; a 405 saying the base branch was modified is tried again on the next pass), **the lane pauses** with `sync pull request #<n> into <staging> cannot be merged: <why>`, and nothing is sent again until you resume it. Do not push to or update the sync pull request's branch: my-ci only merges it at the commit it opened it at, so a changed head stays red. Instead fix what refuses it without touching its branch (approve it, or re-run a check that failed for a reason outside the change) and resume the lane; or merge the target into the staging branch by hand, close the sync pull request, and resume the lane. Resuming without either pauses the lane again: for a refused merge, after sending the same merge once more; for failing checks, without sending anything. When GitHub refuses to open it (HTTP 422, or 403 or 404 that is not a rate limit), the snapshot branch is deleted, the lane's error says `GitHub refused to open the sync pull request …; merge <target> into <staging> by hand`, it is not sent again, and the error stays until the next promotion opens. A sync that was opened but whose answer was lost is found and recorded on the next pass, never opened twice. my-ci only takes up a pull request from this repository's own `lane-sync/` branch whose head is exactly the commit GitHub named in its answer to my-ci's last merge into that branch (or, for a sync an earlier version began, the target commit it created the branch at); a pull request from a fork's branch of the same name, or from the branch after someone pushed to it, is never taken for my-ci's own, and my-ci then opens its own under the next free name. When it leaves its own snapshot branch alone because the branch moved, the lane's error and the new sync pull request's reason name that branch and any pull request from it, so you can close it. When a promotion's `promote/` snapshot moved before its pull request was recorded, the lane's error names that branch and any pull request from it the same way, on the pass that finds it moved; my-ci leaves both alone. In both cases only the branch name and the numbers of this repository's own pull requests are named, never a title.

A **promote now** that finds the staging branch behind the target brings it level first, in the same way (the direct merge, then a sync pull request when that is refused); the promotion opens once the staging branch is level. A conflict on that direct merge pauses the lane as after a promotion.

**Choosing squash or rebase.** With squash or rebase promotion, any lane merge that lands while a promotion is open stops the reset (the staging branch is no longer at the snapshot), so **the lane pauses after that promotion merges** and the branch has to be reset by hand. Promotion with `merge`, the default, has no such step: merging the target back into the staging branch keeps every lane merge, so lanes keep running.

### Pausing and resuming a lane

my-ci pauses a lane itself when a promotion leaves the staging branch needing work by hand (a sync-back conflict, a conflict that keeps a sync pull request from being built, a staging reset it could not or would not do, or a sync pull request that cannot be merged). Every such reason ends with how to resume: `then resume the lane with Resume on the Lanes screen or POST /api/repos/<owner>/<repo>/lanes/<id>/resume`.

- `POST /api/repos/{owner}/{repo}/lanes/{id}/pause` pauses a lane by hand (reason `paused by the operator`) and answers `{"lane": "<id>", "paused": true}`.
- `POST /api/repos/{owner}/{repo}/lanes/{id}/resume` lifts the pause and its reason and answers `{"lane": "<id>", "paused": false}`.

Both are idempotent, change nothing else in the repository's settings, send nothing to GitHub, and answer 404 `Unknown lane` or `Unknown repository`; they have the same login and Origin checks as the dashboard's other write routes. Pausing a lane that is already paused keeps the reason it was paused for. The worker's next pass follows the flag.

These routes are the only way to change an existing lane's `paused` flag. Saving the repository's settings (`PUT /api/repos/{owner}/{repo}`, or the agent API's repository configuration) keeps every existing lane's stored value whatever the request sends, so a settings form opened before a pause cannot lift it, and cannot pause a lane either; a lane new in the request takes the `paused` value it is sent with.

While a lane is paused, its pass result's `error` is the reason it was paused for, and `GET /api/lanes` lists the reason and time under the repository's `paused_reasons` (`{"<id>": {"reason": "…", "at": <epoch seconds>}}`). After Resume the reason is gone from both, from the next pass on; the promotion that paused the lane still records it.

## Auto-merge and lanes

Auto-merge only merges pull requests that target the default branch, but it decides from its own read: a pull request that carries the auto-merge label and matches a lane can be merged into the staging branch if the lane retargets it between that read and the merge, so do not give a lane's pull requests the auto-merge label.

## Rule fields

Lanes are saved with the repository's settings (`PUT /api/repos/{owner}/{repo}`, field `lanes`). A repository has at most four lanes. A client that does not send `lanes` keeps the stored ones; an empty list removes them.

```json
{"lanes": [{
  "id": "deps",
  "enabled": true,
  "staging_branch": "dep_test",
  "match": [{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}]
}]}
```

| Field | Default | Meaning |
|---|---|---|
| `id` | required | 1 to 31 lowercase letters, digits or hyphens, starting with a letter or digit. Unique in the repository. |
| `enabled` | `false` | A disabled lane never matches. |
| `paused` | `false` | A paused lane does nothing. Taken from the request only for a new lane: saving keeps an existing lane's stored value; pause and resume it with the routes in [Pausing and resuming a lane](#pausing-and-resuming-a-lane). |
| `staging_branch` | required | Where routed pull requests go. A valid git branch name, at most 100 characters, unique in the repository. Names starting with `promote/`, `lane-fix/` or `lane-sync/` are reserved for my-ci. |
| `target_branch` | `""` | The branch pull requests are moved away from. Empty means the repository's default branch. Must differ from the staging branch. |
| `create_branch` | `true` | Create a missing staging branch at the target's tip. |
| `match` | required | 1 to 8 matchers. A pull request matches the lane when **any** matcher holds. |
| `green` | `ignore_checks: []` (at most 30) | Check and status names a routed pull request does not need to pass; see [Ignoring checks](#ignoring-checks). |
| `merge` | `method: "squash"` (`merge`, `squash` or `rebase`), `delete_branch: true` | How a green pull request is merged into the staging branch, and whether its head branch is deleted afterwards. |
| `promote` | `enabled: false`, `every_hours: 6` (1–168), `method: "merge"` (`merge`, `squash` or `rebase`), `auto_merge: false` | Promotion of the staging branch to the target; see [Promotion](#promotion). |
| `fix` | see [Fix settings](#fix-settings) | Whether and within which limits an agent fixes red pull requests; `base_wide_threshold` is used by the [diagnosis](#diagnosing-a-red-pull-request). |

A pull request that no lane has routed yet is taken by the first enabled lane, paused or not, in the order the lanes are listed, that matches it.

### Matchers

Every field a matcher sets must hold:

| Field | Meaning |
|---|---|
| `authors` | Up to 20 GitHub logins. The author must be one of them, compared without regard to case. A bot is named with its suffix, such as `dependabot[bot]`; a user account named like a bot never matches it. |
| `labels` | Up to 5 labels. The pull request must carry every one of them. |
| `title_regex` | A regular expression searched in the title, at most 200 characters, without backreferences. |
| `head_prefix` | The head branch name must start with it, at most 100 characters. |

A matcher needs at least one field. A pull request's author writes its title and branch name, so `title_regex` and `head_prefix` are accepted only beside `authors` or `labels`.

### Fix settings

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Let an agent fix red pull requests of the lane (see [Fixing with an agent](#fixing-with-an-agent)). |
| `max_attempts` | `3` (1–5) | Fix attempts per pull request until it is parked, and per staging tip for a fix of the staging branch. |
| `max_usd_per_attempt` | `2.0` (0.1–5) | Full reservation and maximum local charge per attempt. |
| `daily_usd` | `10.0` (0–100) | The charges the lane's attempts may reach per UTC day, attributed to the day each attempt starts. |
| `deny_paths` | `[".github/workflows/"]` | Path prefixes a fix may not write or delete, in any letter case. `./deploy` and `/deploy/` both mean `deploy/`. |
| `max_files` | `30` (1–100) | The most paths one fix may change. |
| `max_bytes` | `200000` (1–1000000) | The most bytes of new content one fix may write in all. |
| `precedents` | `off` (`off`, `shadow` or `on`) | Whether an attempt looks for earlier fixed failures like this one, and whether its agent gets them (see [Precedents](#precedents)). |
| `base_wide_threshold` | `3` (2–20) | How many routed pull requests must fail the same check for it to count as the staging branch's (see [Diagnosing a red pull request](#diagnosing-a-red-pull-request)). |

## Permission it needs

Lanes use the GitHub login my-ci already reports with; they need no new credential. That login needs write access to the repository: **Contents: Read and write** and **Pull requests: Read and write** for a fine-grained token, or the `repo` scope for a classic token. Without it, the lane records which access GitHub reports and sends nothing. Re-running interrupted jobs also needs **Actions: Read and write** for a fine-grained token (the `repo` scope covers it for a classic token); without it, the diagnosis of a possibly flaky pull request says the read of its check runs failed, or the re-run records GitHub's refusal, and nothing else is affected. A fix is pushed, and a fix of the staging branch is opened as a pull request, with the same **Contents** and **Pull requests** write access; a fix that changes a workflow file (only possible once `.github/workflows/` is removed from `deny_paths`) also needs **Workflows: Read and write** (the `workflow` scope). Grant it to that login on the worker host; my-ci does not add credentials. Retargeting is never attempted for a pull request from a fork, and a fix is never pushed to one.

## Results and settings

Each decision is logged by the worker with the `lanes` tag; an unchanged message is logged once. Find them under **Logs**.

- `GET /api/lanes` lists every repository that has lanes: its lanes, the result of the last pass (per lane: an error, the routed pull requests counted by state, the pull requests that were not routed with the reason, and each merge request with its outcome and, after a merge, what happened to the head branch), the routed pull requests with their state and reason, and why each paused lane was paused (`paused_reasons`).
- `GET /api/lanes/settings` and `PUT /api/lanes/settings` read and set `interval_seconds`.
- `GET /api/repos/{owner}/{repo}/lane-choices` is what the rules editor offers: the repository's `branches` and `labels` as GitHub lists them (read with the login my-ci already uses, at most 300 of each), the `authors` of the pull requests my-ci has seen, newest first, and the `default_branch`. When GitHub cannot be read, the lists it would fill are empty and `error` says why; the editor then takes typed values. It changes nothing.
- `POST /api/repos/{owner}/{repo}/lanes/{id}/promote` asks for a promotion at the next pass (see [When a promotion opens](#when-a-promotion-opens)).
- `POST /api/repos/{owner}/{repo}/lanes/{id}/pause` and `…/resume` pause and resume a lane (see [Pausing and resuming a lane](#pausing-and-resuming-a-lane)).
- `GET /api/lanes` also carries, on each routed, promotion or `base-fix` pull request, its `attempts` (the re-runs, branch updates and fix attempts so far, oldest first, `checks` as a list), and per repository its `promotions` (`lane`, `branch`, `number`, `state`, `included`, `reason`, `created`, `finished`, `paused`), `staging_attempts` (attempts tied to no tracked pull request: a fix of the staging branch, `number` 0, that is running or pushed nothing) and `fix_spent_today` (per lane id, what its attempts were charged since midnight UTC, the measure of `fix.daily_usd`). The agent API's `GET /lanes` returns exactly the same JSON.
- `GET /api/lanes/attempts/{id}` returns one attempt with its summary, outcome, cost and the end of its agent log (at most 64 KiB, from `$LOCALCI_DATA/lanes/<id>/agent.log`), with the repository's CI and review credentials redacted, and how many [precedents](#precedents) it had when it looked for any. The agent API's `GET /lanes/attempts/{id}` returns the same attempt without the log, with its size as `log_bytes` instead: the redaction covers the stored credentials only, not anything else the agent printed.

## Walk-through: the Lanes screen and the rules editor

This walk-through sets up the example lane for a repository `example/atlas` whose default branch is `main`: Dependabot pull requests and pull requests labelled `refactor` go to `dep_test`, green ones merge there with squash, and `dep_test` is promoted to `main` every 6 hours.

1. **Watch or run the repository.** In **Manage → Repositories**, choose **Configure** on `example/atlas` and pick **Watch** or **Run local checks**. Lanes do nothing on a repository that is off.
2. **Add the lane.** In the same dialog, open the **Lanes** section and choose **Add lane**. It offers starting points: **Dependency updates** (Dependabot and Renovate, promoted every 6 hours), **Agent branches** (branches starting with `factory/` by the login my-ci uses) and **Blank lane**. Each fills a lane that starts **Off**, with a free id and staging branch. For this example choose **Dependency updates**, then adjust:
   - **Lane id** `deps` (fixed once the lane is saved: the worker would read a new id as this lane removed, its pull requests released, and a new one added), **Staging branch** `dep_test`, **Target branch** *Default branch (main)*; turn **Lane on** on and keep **Create the staging branch** on. The target is picked from the repository's branches; the staging branch suggests them too and accepts a new name, and says whether that branch exists or will be created.
   - **Matcher 1**: **Authors** `dependabot[bot]` (remove `renovate[bot]`). Authors and labels are lists: pick a suggestion (the common bots, recent pull-request authors, the repository's labels) or type one and press Enter. Choose **Add matcher**; **Matcher 2**: **Labels** `refactor`. A pull request joins the lane when any one matcher holds.
   - **Merge method** Squash, **Delete the pull request's branch after merging** on, **Checks not required**: `mergecraft review` and `mergecraft-approval`, one per line.
   - **Promote the staging branch** on, every 6 hours, by merge commit. Leave **Fix failing pull requests with an agent** off until you have run [the live check](#before-turning-fixing-on-the-live-check); then turn it on with 3 attempts. The cost, size and path limits of fixes are under **Advanced: spending, size and path limits for fixes**, collapsed by default.

   Each part of the editor says in one line what it does, every text box shows an example, and the sentence at the top of the lane says the rule as it stands, for example "Pull requests by dependabot[bot], or labelled refactor, opened against main merge into dep_test once their checks pass, then promote to main every 6 hours (you merge each promotion)." The editor changes nothing it is not told to: a lane opened and closed unchanged is saved exactly as it was.

   The box under the fields says what saving will do: which open pull requests are retargeted from `main` to `dep_test` (on watched-only repositories too), how green ones merge and when promotions open. With promotion by squash or rebase it also explains the consequence: after a promotion merges, `dep_test` is reset to `main`, and if a lane merge landed on `dep_test` while the promotion was open, the lane pauses after that promotion merges until the branches are brought together by hand; promoting with a merge commit avoids this. When `.github/workflows/` is taken out of the denied paths, it says that fixes may then change workflow files.
3. **Save repository settings.** The lane is saved with the rest of the repository's settings. When the dashboard refuses a value, the message appears beside the field it concerns, for example "Title and branch name are written by the pull request's author; add an author or a label" beside a matcher that only has a title pattern, and nothing is saved.
4. **Watch it work.** Open **Lanes** in the main navigation. Each lane shows its rule as a sentence ("Pull requests by dependabot[bot], or labelled refactor, go to dep_test; promoted to main every 6 hours; fixing on, 3 attempts"), when it next promotes, and its routed pull requests grouped by state (`Waiting`, `Red`, `Fixing`, `Green`, `Merged`, `Parked`, `Released`), each with its reason. A red pull request names its diagnosis, for example `red (base-wide)` or `red (flaky)`, and a fixing one reads, for example, `fixing 2/3`: two of its three fix attempts used. A red pull request that has used fix attempts says so, for example `red (own), 1/3 fix attempts used`. An open promotion pull request is listed apart, under **Promotion**, with its snapshot branch and target and, once green and waiting for you to merge it, `ready; waiting for the operator to merge`; it has no Retry or Release. An open [fix of the staging branch](#fixing-the-staging-branch) is listed apart too, under **Staging-branch fix**, with its `lane-fix/` branch and the staging branch it goes into; it has no Retry or Release either. With fixing on (or after anything was charged today), the lane shows what its attempts were charged today against `daily_usd`, for example `Fix spending today (UTC): $6.00 of $10.00`. When the lane cannot act, for example because the login lacks write access, the reason is the first thing in its panel; a paused lane starts with why and since when it was paused. **Edit rules** opens the lane in the repository dialog.
5. **Act on it.** Every control first says what it will do and to what; cancelling sends nothing.
   - **Pause** a lane: nothing is routed, fixed, merged or promoted while it is paused, and its pull requests keep their states. **Resume** undoes it; its confirmation repeats why the lane was paused and says that my-ci does not check the staging branch again before resuming, so fix the cause first. An Off lane has no Pause: it does nothing already, and **Edit rules** turns it on.
   - **Retry** a parked pull request: its fix attempts start again from 0 and it leaves `Parked` at the lane's next pass, where it is judged again.
   - **Release** a pull request: it stays on `dep_test` as its base, but my-ci stops tracking it; it is not merged, fixed or moved back.
   - **Promote now** (shown once the lane reports its next promotion time, for a lane that is on, promotes and is not paused; not while a promotion is open): the next pass opens a promotion from a snapshot of `dep_test` to `main` if `dep_test` is ahead, skipping only the wait. It reads as requested until the worker has taken the request.

   These are requests: the dashboard stores them and never calls GitHub. The screen shows "requested; applies at the next pass" until the lanes payload shows the change, so nothing reads as done before the worker has done it. A request the dashboard refuses, for example a retry of a pull request that is no longer parked, is shown in that pull request's row or the lane's panel until the row or lane changes or you dismiss it, and announced to screen readers; focus returns to the control. Hovering a group heading, or selecting it with Help on, says what the state means.
6. **Read an attempt.** When a lane has made attempts (re-runs of interrupted jobs, branch updates, fix attempts on a pull request and fixes of the staging branch), its panel lists them, oldest first; a fix of the staging branch that opened no pull request is listed against the staging branch. **View attempt** shows the summary, outcome, class, cost, the heads before and after, and the end of the agent log as plain text when one was kept.

## Operator requests

| Route | Does | Refused with |
|---|---|---|
| `POST /api/repos/{owner}/{repo}/lanes/{id}/pause`, `/resume` | Sets the lane's `paused` in the repository's settings; answers `{"lane", "paused"}`. Idempotent. These two routes are the only way to change `paused`: saving the repository settings keeps each existing lane's stored value, so a dialog opened before a pause cannot lift it. | 404 `Unknown lane` or `Unknown repository` |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/promote` | Stores a promote-now request; asking twice is one request. `GET /api/lanes` shows it in the repository's `promote_requested` (by lane id) until the worker has consumed it. | 409 `Lane <id> is off`, `Promotion is off for lane <id>` or `Lane <id> is paused` (checked in that order), storing nothing; 404 as above |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/prs/{number}/retry` | Sets the routed pull request's `request` to `retry`. | 409 `Only a parked pull request can be retried`; 404 `Unknown pull request` (no such pull request in that lane) |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/prs/{number}/release` | Sets the routed pull request's `request` to `release`. | 409 `This pull request has already left the lane` (merged or released); 404 as above |

They use the dashboard's login and Origin check like its other write routes. None calls GitHub. At the start of the next pass of an enabled, unpaused lane, the worker applies the requests, before routing and tracking: `retry` resets the fix attempts to 0 and moves a still-parked pull request to `waiting`, so it is judged in the same pass; `release` makes a pull request still in the lane `released` with the reason `released by the operator`, without merging, retargeting or any other write. A request that no longer fits the pull request's state is dropped. A paused lane's requests wait until it is resumed. `GET /api/lanes` shows a pending request in each routed pull request's `request` field.

Agent tokens can read the lanes and attempts without their logs (`read`) and ask for a promotion or a retry (`write-runs`) over the agent API and MCP; pausing, resuming and releasing are dashboard-only. See [Agent access](agent-access.md#merge-lanes).
