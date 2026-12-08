# Merge lanes

A **lane** is a per-repository rule that collects matching pull requests on a staging branch instead of the main branch. For example, a lane can take every pull request opened by `dependabot[bot]`, and every pull request labelled `refactor`, and move them onto a branch named `dep_test`.

**A lane retargets pull requests and merges the green ones.** When a matching pull request targets the lane's target branch, my-ci changes that pull request's base branch to the staging branch on GitHub. It then follows each routed pull request's checks and merges it into the staging branch once they pass (see [States](#states) and [Merging into the staging branch](#merging-into-the-staging-branch)). A red pull request is diagnosed: my-ci says why it is red, re-runs jobs that were interrupted and updates a branch that is behind the staging branch, at most once each per head (see [Diagnosing a red pull request](#diagnosing-a-red-pull-request)). With promotion on, it also opens a pull request from the staging branch to the target branch every few hours (see [Promotion](#promotion)). Fixing a red pull request with an agent is stored with the lane but **not active yet** (see [What is not active yet](#what-is-not-active-yet)).

**Lanes work on watched-only repositories.** A repository needs to be either run locally or watched (**Repositories → Configure → Watch**). A lane never queues a run, and never lifts the hold on pull requests opened by bots.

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
| `fixing` | my-ci re-ran its interrupted jobs or updated its branch, and the checks of that head have not finished yet. |
| `green` | It passes the gate below. It is merged on this pass, or the reason says why not: another pull request of the lane was merged first, or GitHub refused or has not finished the merge. |
| `merged` | GitHub reads it back as merged into the staging branch. |
| `released` | It stopped matching, someone changed its base away from the staging branch, it was closed, or it was merged into another branch outside the lane. |

A routed pull request that is no longer open is read once more from GitHub: merged into the staging branch is `merged`, merged into another branch is `released` with the reason `merged into <branch> outside the lane`, closed is `released` with the reason `closed`. If that read fails, nothing changes and the next pass reads it again. `merged` and `released` pull requests are not read again.

A new head that someone other than my-ci pushed resets the pull request's fix attempts to 0 and takes it out of `parked`; a head my-ci's own fix or branch update made does neither. A `fixing` pull request keeps its state and reason, and is not merged, while its attempt is running: an attempt this worker started less than an hour ago that has not finished. A re-run or branch update finishes when the checks of the head it is about have finished (or the pull request is closed, or someone pushed a new head); the next pass judges the pull request again. An attempt left unfinished by a worker that stopped does not hold it; the pull request is judged again. Such a re-run or branch update, and one whose checks have not finished after an hour, is closed with the outcome `no-verdict` and a summary saying no verdict was seen in time; it still counts as that head's re-run or update. (`parked` and fix attempts belong to the fix stage, which is not active yet.)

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
| `conflict` | GitHub reports it `CONFLICTING`. | Nothing: updating the branch cannot solve a conflict. It stays `red` with `no automatic fix: fixing is off for this lane`, or `no automatic fix: fixing is not active yet` when `fix.enabled` is on. |
| `base-wide` | A failing check also fails on the staging branch's own tip, or fails plainly on at least `fix.base_wide_threshold` (default 3) of the lane's open routed pull requests, this one included, or on all of them when there are two or more but fewer than the threshold. A job that was cancelled, timed out or failed to start on a pull request (a runner outage, say) does not count towards that: pull requests that share only such a job are `flaky`, and each gets its one re-run. | Nothing to the pull request: the staging branch needs the fix, so the failure is not charged to each pull request. It stays `red` with `the same check fails on the staging branch <name>; fix the staging branch` or `the same check fails on <n> pull requests of this lane; fix the staging branch`. |
| `flaky` | Every failing check is a check run of a GitHub Actions workflow that was cancelled, timed out or failed to start (`CANCELLED`, `TIMED_OUT`, `STARTUP_FAILURE`). | Re-runs the failed jobs of each of those workflow runs, once for this head. |
| `stale` | Its base commit is not the staging branch's current tip. | Updates the pull request's branch from the staging branch, once for this head and at most 3 times in all (see below). After 3 updates it stays `red` with `it is behind the staging branch <name>; my-ci has stopped updating it after 3 updates`. |
| `own` | Otherwise: the failure is the pull request's own. | Nothing: it stays `red` with `no automatic fix: fixing is off for this lane`, or `no automatic fix: fixing is not active yet` when `fix.enabled` is on. |

**A plain failure is never re-run.** A check that failed (`FAILURE`), a failed status (not a check run), or a check run that no workflow made (a third-party app's check) is never retried, and one of them beside a cancelled job means nothing is re-run: a lane does not hide a real failure behind retries.

**At most one re-run and one branch update per head.** Before either, my-ci reads the pull request again and sends nothing when it was closed, became a draft, moved off the staging branch or got a new head since the pass's read (`its head moved before the re-run; the next pass decides again`). It records the attempt before sending the request, and its outcome after:

- Re-run: `POST repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs` for each distinct workflow run, smallest id first. The pull request becomes `fixing` with `re-running failed jobs (workflow run <id>)`. GitHub re-runs every failed job of that workflow run, not only the interrupted ones: a job of the same run that plainly failed is re-run too, including one whose check the lane ignores (a plainly failing check the lane requires means nothing is re-run at all).
- Branch update: `PUT repos/{repo}/pulls/{n}/update-branch` naming the head it was decided for (`expected_head_sha`), so GitHub refuses it (HTTP 422) when the head moved. my-ci reads the pull request back and records the new head as its own, so the update does not reset fix attempts. GitHub may make the new head only after answering; if the worker stops before reading it, the next worker reads the new head's parents once, and a merge commit with two parents, one of them the old head, is recorded as the update's. Any other new head, or one whose parents cannot be read, counts as someone else's push. Conversely, while a worker waits for its update's new head, the first new head it reads is taken as the update's, even if the author pushed it. The pull request becomes `fixing` with `updating the branch from <staging branch>`.
- A refusal (HTTP 422, or HTTP 403 or 404 that is not a rate limit), and a request that got no answer at all, use up that head's one attempt: GitHub may have acted. The pull request stays `red`, and the reason says what GitHub answered, for example `GitHub refused to re-run workflow run 77 (HTTP 403)`.
- A transient failure (a server error, HTTP 429, a rate-limited HTTP 403, or no connection to GitHub) does not count: the reason ends with `the next pass tries again`, and it does.

**At most 3 branch updates per pull request.** Each update makes a new head, so "once per head" alone would update a pull request that fails on its own again after every move of the staging branch, restarting all its checks each time. my-ci therefore sends at most 3 branch updates to a pull request since the last head someone other than my-ci pushed (the same event that resets its fix attempts); a request GitHub refused or that got no answer counts, a transient failure does not. When someone else pushes a new head, the count starts again. Note that a branch update by my-ci adds a merge commit Dependabot did not make, and Dependabot then stops rebasing that pull request itself; ask it to with a `@dependabot rebase` comment, or close the pull request and let Dependabot open it again.

The attempts are stored, so a restarted worker does not repeat them. A new head pushed by anyone else gets its own re-run and update. A pull request whose re-run or update did not help is diagnosed again with those remedies used up, usually as `own`.

**Decided from complete reads.** my-ci reads the staging branch's tip and its checks once per lane per pass, and only when the lane has a red pull request. The workflow runs to re-run come from a read of the head's check runs made only for a pull request that may be `flaky`. If either read fails or lists more than 100 checks, the pull request stays `red` with `not diagnosed: ...` and nothing is sent; the next pass reads again. These reads are separate from the one auto-merge shares, so a token that cannot read workflow runs breaks only the diagnosis.

**What is kept.** Each re-run and branch update is stored as an attempt of the pull request: its kind, the head before (and after, for an update), the class, the failing check names, the outcome and a one-line summary. No log or diff is stored. The fix stage, when active, will hand an agent the end of each failing job's log (the last 200 lines, at most 20 KB per job, 60 KB in all, at most 6 jobs), the pull request's diff (at most 200 KB) and the earlier attempts. Every one of those texts passes my-ci's redaction of the repository's stored CI and review credentials (and their base64 and URL-encoded forms, and anything shaped like a GitHub token) before it is kept or handed on, and a cut is marked.

## Merging into the staging branch

On each pass, for each lane, my-ci merges the `green` pull requests in the order GitHub lists them (oldest first), **one merge per lane per pass**:

- The merge request names the head commit the gate passed and the lane's merge method. GitHub refuses it (HTTP 409) when the head moved since; the pull request stays `green` with that reason and the next pass decides again on the new head.
- A pull request counts as `merged` only when GitHub reads it back as merged into the staging branch. If someone changed its base just before the merge and GitHub merged it into that branch instead, it is `released` with `merged into <branch> outside the lane`, and its head branch is not deleted. When GitHub answers the merge request but reports the pull request still open, the reason is `merge requested; GitHub says OPEN` and the next pass decides again.
- When the merge request went out but reading it back failed, the reason says so. The next pass that finds the pull request merged records it and then does everything a merge read back at once does: deletes the head branch under the rules below and updates the dashboard.
- When GitHub refuses the merge (for example HTTP 405 for branch protection), the reason says why, the pull request stays `green`, and the lane's next green pull request may be merged in the same pass, since nothing landed. A server error, rate limit or network error is not remembered: the next pass tries again.
- Once a merge request has gone through (or its answer was lost), the lane's other green pull requests wait with `#<n> merged first; checking again next interval`: the staging branch moved, so their checks and mergeability are worked out again.
- After a merge, the head branch is deleted when `merge.delete_branch` is on (the default), under auto-merge's rules: never the default branch, never a branch another open pull request targets, and never a branch someone pushed to after the merged head. An error while deleting it is recorded with the merge in the lane's result; the merge stays recorded and the rest of the pass goes on.

**Merge queues on the staging branch are not supported by lanes yet:** a merge GitHub queues instead of merging takes the lane's one merge per pass, so the lane's other green pull requests wait for as long as it stays queued.

my-ci merges routed pull requests only into a lane's staging branch. The target branch is reached only through a promotion pull request, under the target branch's own rules.

## Promotion

With `promote.enabled`, a lane brings its staging branch to the target branch through a **promotion pull request**.

### When a promotion opens

On a pass, a lane opens a promotion when all of these hold (the lane's result shows the time of the next one as `next_promotion`):

- no promotion of the lane is open: a lane has at most one, also across a worker restart;
- `promote.every_hours` (default 6, 1–168) have passed since the lane's last promotion was opened, whatever became of it (merged, closed, or refused by GitHub), or the lane has none. An opening time later than the worker's clock (a clock that went back) is counted as the time of the pass that finds it, so it holds the lane for one interval at most;
- GitHub reports the staging branch ahead of the target (`compare`, `ahead_by > 0`);
- no base-fix pull request of the lane is being fixed.

The interval is counted from the stored opening time, so a restarted worker neither opens a second promotion nor forgets when the last one was. A changed `every_hours` applies at the next pass.

**Promote now** (`POST /api/repos/{owner}/{repo}/lanes/{id}/promote`) stores a request; the dashboard sends nothing to GitHub. The next pass treats the lane as if the interval had passed; every other condition still holds. The request stays until a promotion opens or the staging branch is found not ahead, so it also waits while a promotion is open (and, if the lane is paused after the request, until it is resumed). The route answers, in this order, 404 `Unknown repository` or `Unknown lane`, 409 `Lane <id> is off` for a lane that is turned off, 409 `Promotion is off for lane <id>` for a lane whose promotion is off, and 409 `Lane <id> is paused` for a paused lane, and stores nothing then. `GET /api/lanes` shows per lane whether a request is pending (`promote_requested`).

### What it opens

1. A **snapshot branch** `promote/<staging>-<YYYYMMDD-HHMM>` (UTC) at the staging branch's tip. When that name exists, my-ci tries `-2`, `-3` and so on, and never touches the existing branch.
2. One pull request from the snapshot branch to the target branch, titled `chore(<lane id>): promote <staging> (<n> pull requests)`. Its body names the snapshot commit and lists the lane's pull requests merged into the staging branch that no merged promotion of the lane carried, with title and author (at most 60, then how many more). Titles and authors are escaped for Markdown, and authors are written without `@`, so the body mentions nobody.

Both are read back from GitHub before the promotion is recorded. When GitHub refuses the pull request (HTTP 422, or 403 or 404 that is not a rate limit), the snapshot branch is deleted and the refusal is recorded; the next promotion waits for the interval or a promote-now. When an answer is lost or GitHub is briefly unavailable, nothing is recorded and the next pass finishes the same promotion: it records the pull request GitHub opened, or opens it from the snapshot branch it created, and never opens a second one.

**Why a snapshot.** The pull request's head is the snapshot branch, not the staging branch, so routed pull requests merged into the staging branch while the promotion is open do not change it: its checks and review are not restarted by every lane merge. Those merges go into the next promotion.

### Gate and merge

The promotion pull request is tracked with the lane's pull requests (`kind: promotion`) and judged by [the same gate](#what-green-means), with three differences: its base is the target branch, **no check is ignored** (`green.ignore_checks` applies to routed pull requests only), and the method checked is `promote.method`. For a repository my-ci runs, the promotion needs my-ci's own run: a `my-ci` result on its head, and my-ci's latest run of that head on the target branch's tip, passed, as for auto-merge. A lane never queues that run. The promotion is opened by the login my-ci uses, so when that login is a bot account, its run is held like any bot-authored pull request until an operator releases it, and the promotion stays `waiting` meanwhile.

**Who merges it.** By default the operator does: a green promotion stays `green` with `ready; waiting for the operator to merge`, and my-ci never merges it. With `promote.auto_merge: true`, my-ci merges it at the head the gate passed with `promote.method`. A red promotion is not [diagnosed](#diagnosing-a-red-pull-request) or remedied.

### After it merges or closes

- **Merged with `promote.method: merge` (the default):** my-ci asks GitHub to merge the target branch into the staging branch (`POST merges`), which brings the promotion's merge commit, and anything else that landed on the target, into the staging branch. A conflict (HTTP 409) pauses the lane with `staging branch conflicts with <target>; merge <target> into it by hand`, followed by how to resume the lane. When GitHub refuses the merge otherwise (HTTP 403, 404 or 422, typically because a rule requires pull requests on the staging branch), the lane's error says `staging branch <staging> could not be brought level with <target> (HTTP <n>)`, names that cause, and says what to do: merge the target into the staging branch through a pull request, or allow my-ci's login to bypass that rule. The refusal is recorded once and not sent again; the error stays in the lane's result until the next promotion opens, which happens as usual. A server error, rate limit or network error is tried again on the next pass; meanwhile no new promotion opens.
- **Merged with `squash` or `rebase`:** what landed on the target has none of the staging branch's commits, so the staging branch is **reset to the target's tip** with one forced update of the branch (`PATCH git/refs/heads/<staging>` with `force: true`). This is the only change a lane makes to a branch that is not a fast forward, and it is logged at warning level with both commits. The branch is never deleted, so no pull request against it is closed. Just before the update my-ci reads the staging branch again (it must still be at the promotion's snapshot commit) and lists the open pull requests against it again (there must be none); afterwards it reads the branch back. When a check fails, when GitHub reports another commit afterwards, or when GitHub refuses the update, the lane pauses with the reason, and you reset the branch yourself, then resume the lane. A refusal (any HTTP 4xx other than 401, 408, 429 or a rate-limited 403) usually means branch protection blocks force pushes to the staging branch; the reason says so and suggests resetting the branch by hand or switching the promotion method to `merge`. It is not sent again. A server error, rate limit or network error is tried again on the next pass.

  GitHub cannot make the forced update conditional on the staging branch's old tip. A merge into the staging branch by someone other than my-ci in the instant between the check and the update is therefore dropped from the branch; its commit stays reachable from its merged pull request. my-ci itself never merges into a lane's staging branch while it resets it. **Squash or rebase promotion needs a staging branch that lets my-ci's login force-update it; merge-commit promotion, the default, needs neither a force update nor that permission.**
- **Closed without merging:** recorded as `closed`; the next promotion is due after the interval.
- **Merged into another branch** (someone changed its base): recorded as `closed` with `merged into <branch> outside the lane`, with no sync-back or reset.

In every case the snapshot branch is then deleted, under the same rules as a routed pull request's head branch: it is kept when someone pushed to it after the head GitHub reports, or another open pull request targets it.

**Choosing squash or rebase.** With squash or rebase promotion, any lane merge that lands while a promotion is open stops the reset (the staging branch is no longer at the snapshot), so **the lane pauses after that promotion merges** and the branch has to be reset by hand. Promotion with `merge`, the default, has no such step: merging the target back into the staging branch keeps every lane merge, so lanes keep running.

### Pausing and resuming a lane

my-ci pauses a lane itself when a promotion leaves the staging branch needing work by hand (a sync-back conflict, or a staging reset it could not or would not do). Every such reason ends with how to resume: `then resume the lane with Resume on the Lanes screen or POST /api/repos/<owner>/<repo>/lanes/<id>/resume`.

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
| `staging_branch` | required | Where routed pull requests go. A valid git branch name, at most 100 characters, unique in the repository. Names starting with `promote/` or `lane-fix/` are reserved for my-ci. |
| `target_branch` | `""` | The branch pull requests are moved away from. Empty means the repository's default branch. Must differ from the staging branch. |
| `create_branch` | `true` | Create a missing staging branch at the target's tip. |
| `match` | required | 1 to 8 matchers. A pull request matches the lane when **any** matcher holds. |
| `green` | `ignore_checks: []` (at most 30) | Check and status names a routed pull request does not need to pass; see [Ignoring checks](#ignoring-checks). |
| `merge` | `method: "squash"` (`merge`, `squash` or `rebase`), `delete_branch: true` | How a green pull request is merged into the staging branch, and whether its head branch is deleted afterwards. |
| `promote` | `enabled: false`, `every_hours: 6` (1–168), `method: "merge"` (`merge`, `squash` or `rebase`), `auto_merge: false` | Promotion of the staging branch to the target; see [Promotion](#promotion). |
| `fix` | see below | `base_wide_threshold` is used by the [diagnosis](#diagnosing-a-red-pull-request); the rest is stored and validated, not active yet. |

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

## Permission it needs

Lanes use the GitHub login my-ci already reports with; they need no new credential. That login needs write access to the repository: **Contents: Read and write** and **Pull requests: Read and write** for a fine-grained token, or the `repo` scope for a classic token. Without it, the lane records which access GitHub reports and sends nothing. Re-running interrupted jobs also needs **Actions: Read and write** for a fine-grained token (the `repo` scope covers it for a classic token); without it, the diagnosis of a possibly flaky pull request says the read of its check runs failed, or the re-run records GitHub's refusal, and nothing else is affected. Grant it to that login on the worker host; my-ci does not add credentials. Retargeting is never attempted for a pull request from a fork.

## Results and settings

Each decision is logged by the worker with the `lanes` tag; an unchanged message is logged once. Find them under **Logs**.

- `GET /api/lanes` lists every repository that has lanes: its lanes, the result of the last pass (per lane: an error, the routed pull requests counted by state, the pull requests that were not routed with the reason, and each merge request with its outcome and, after a merge, what happened to the head branch), the routed pull requests with their state and reason, and why each paused lane was paused (`paused_reasons`).
- `GET /api/lanes/settings` and `PUT /api/lanes/settings` read and set `interval_seconds`.
- `POST /api/repos/{owner}/{repo}/lanes/{id}/promote` asks for a promotion at the next pass (see [When a promotion opens](#when-a-promotion-opens)).
- `POST /api/repos/{owner}/{repo}/lanes/{id}/pause` and `…/resume` pause and resume a lane (see [Pausing and resuming a lane](#pausing-and-resuming-a-lane)).
- `GET /api/lanes` also carries, on each routed or promotion pull request, its `attempts` (the re-runs and branch updates so far, oldest first, `checks` as a list), and per repository its `promotions` (`lane`, `branch`, `number`, `state`, `included`, `reason`, `created`, `finished`, `paused`). The agent API's `GET /lanes` returns exactly the same JSON.
- `GET /api/lanes/attempts/{id}` returns one attempt with its summary, outcome, cost and the end of its agent log (at most 64 KiB, from `$LOCALCI_DATA/lanes/<id>/agent.log`), with the repository's CI and review credentials redacted. The agent API's `GET /lanes/attempts/{id}` returns the same attempt without the log, with its size as `log_bytes` instead: the redaction covers the stored credentials only, not anything else the agent printed.

## Walk-through: the Lanes screen and the rules editor

This walk-through sets up the example lane for a repository `example/atlas` whose default branch is `main`: Dependabot pull requests and pull requests labelled `refactor` go to `dep_test`, green ones merge there with squash, and `dep_test` is promoted to `main` every 6 hours.

1. **Watch or run the repository.** In **Manage → Repositories**, choose **Configure** on `example/atlas` and pick **Watch** or **Run local checks**. Lanes do nothing on a repository that is off.
2. **Add the lane.** In the same dialog, open the **Lanes** section and choose **Add lane**. Fill in:
   - **Lane id** `deps` (fixed once the lane is saved: the worker would read a new id as this lane removed, its pull requests released, and a new one added), **Staging branch** `dep_test`, **Target branch** empty (the default branch, `main`); turn **Lane on** on and keep **Create the staging branch** on.
   - **Matcher 1**: **Authors** `dependabot[bot]`. Choose **Add matcher**; **Matcher 2**: **Labels** `refactor`. A pull request joins the lane when any one matcher holds.
   - **Merge method** Squash, **Delete the pull request's branch after merging** on, **Checks not required**: `mergecraft review` and `mergecraft-approval`, one per line.
   - **Fix red pull requests with an agent** on with 3 attempts, and **Promote the staging branch** on, every 6 hours, by merge commit. The cost, size and path limits of fixes are under **Advanced fix limits**.

   The box under the fields says what saving will do: which open pull requests are retargeted from `main` to `dep_test` (on watched-only repositories too), how green ones merge and when promotions open. With promotion by squash or rebase it also explains the consequence: after a promotion merges, `dep_test` is reset to `main`, and if a lane merge landed on `dep_test` while the promotion was open, the lane pauses after that promotion merges until the branches are brought together by hand; promoting with a merge commit avoids this. When `.github/workflows/` is taken out of the denied paths, it says that fixes may then change workflow files.
3. **Save repository settings.** The lane is saved with the rest of the repository's settings. When the dashboard refuses a value, the message appears beside the field it concerns, for example "Title and branch name are written by the pull request's author; add an author or a label" beside a matcher that only has a title pattern, and nothing is saved.
4. **Watch it work.** Open **Lanes** in the main navigation. Each lane shows its rule as a sentence ("Pull requests by dependabot[bot], or labelled refactor, go to dep_test; promoted to main every 6 hours; fixing on, 3 attempts"), when it next promotes, and its routed pull requests grouped by state (`Waiting`, `Red`, `Fixing`, `Green`, `Merged`, `Parked`, `Released`), each with its reason. A red pull request names its diagnosis, for example `red (base-wide)` or `red (flaky)`, and a fixing one reads, for example, `fixing 2/3`: two of its three fix attempts used. An open promotion pull request is listed apart, under **Promotion**, with its snapshot branch and target and, once green and waiting for you to merge it, `ready; waiting for the operator to merge`; it has no Retry or Release. When the lane cannot act, for example because the login lacks write access, the reason is the first thing in its panel; a paused lane starts with why and since when it was paused. **Edit rules** opens the lane in the repository dialog.
5. **Act on it.** Every control first says what it will do and to what; cancelling sends nothing.
   - **Pause** a lane: nothing is routed, fixed, merged or promoted while it is paused, and its pull requests keep their states. **Resume** undoes it; its confirmation repeats why the lane was paused and says that my-ci does not check the staging branch again before resuming, so fix the cause first. An Off lane has no Pause: it does nothing already, and **Edit rules** turns it on.
   - **Retry** a parked pull request: its fix attempts start again from 0 and it leaves `Parked` at the lane's next pass, where it is judged again.
   - **Release** a pull request: it stays on `dep_test` as its base, but my-ci stops tracking it; it is not merged, fixed or moved back.
   - **Promote now** (shown once the lane reports its next promotion time, for a lane that is on, promotes and is not paused; not while a promotion is open): the next pass opens a promotion from a snapshot of `dep_test` to `main` if `dep_test` is ahead, skipping only the wait. It reads as requested until the worker has taken the request.

   These are requests: the dashboard stores them and never calls GitHub. The screen shows "requested; applies at the next pass" until the lanes payload shows the change, so nothing reads as done before the worker has done it. A request the dashboard refuses, for example a retry of a pull request that is no longer parked, is shown in that pull request's row or the lane's panel until the row or lane changes or you dismiss it, and announced to screen readers; focus returns to the control. Hovering a group heading, or selecting it with Help on, says what the state means.
6. **Read an attempt.** When a lane has made attempts on a pull request (today: re-runs of interrupted jobs and branch updates), its panel lists them; **View attempt** shows the summary, outcome, class, cost, the heads before and after, and the end of the agent log as plain text when one was kept.

## Operator requests

| Route | Does | Refused with |
|---|---|---|
| `POST /api/repos/{owner}/{repo}/lanes/{id}/pause`, `/resume` | Sets the lane's `paused` in the repository's settings; answers `{"lane", "paused"}`. Idempotent. These two routes are the only way to change `paused`: saving the repository settings keeps each existing lane's stored value, so a dialog opened before a pause cannot lift it. | 404 `Unknown lane` or `Unknown repository` |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/promote` | Stores a promote-now request; asking twice is one request. `GET /api/lanes` shows it in the repository's `promote_requested` (by lane id) until the worker has consumed it. | 409 `Lane <id> is off`, `Promotion is off for lane <id>` or `Lane <id> is paused` (checked in that order), storing nothing; 404 as above |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/prs/{number}/retry` | Sets the routed pull request's `request` to `retry`. | 409 `Only a parked pull request can be retried`; 404 `Unknown pull request` (no such pull request in that lane) |
| `POST /api/repos/{owner}/{repo}/lanes/{id}/prs/{number}/release` | Sets the routed pull request's `request` to `release`. | 409 `This pull request has already left the lane` (merged or released); 404 as above |

They use the dashboard's login and Origin check like its other write routes. None calls GitHub. At the start of the next pass of an enabled, unpaused lane, the worker applies the requests, before routing and tracking: `retry` resets the fix attempts to 0 and moves a still-parked pull request to `waiting`, so it is judged in the same pass; `release` makes a pull request still in the lane `released` with the reason `released by the operator`, without merging, retargeting or any other write. A request that no longer fits the pull request's state is dropped. A paused lane's requests wait until it is resumed. `GET /api/lanes` shows a pending request in each routed pull request's `request` field.

Agent tokens can read the lanes and attempts without their logs (`read`) and ask for a promotion or a retry (`write-runs`) over the agent API and MCP; pausing, resuming and releasing are dashboard-only. See [Agent access](agent-access.md#merge-lanes).

## What is not active yet

This section is accepted and stored so that saved lanes keep their settings, but my-ci does not act on them yet:

| Section | Fields and defaults | Planned behaviour |
|---|---|---|
| `fix` | `enabled: false`, `max_attempts: 3` (1–5), `max_usd_per_attempt: 2.0` (0.1–5), `daily_usd: 10.0` (0–100), `deny_paths: [".github/workflows/"]`, `max_files: 30` (1–100), `max_bytes: 200000` (1–1000000); `base_wide_threshold: 3` (2–20) is already used by the diagnosis | Let an agent propose a fix for a red pull request. With `enabled: true` a red pull request's reason ends with `no automatic fix: fixing is not active yet`. |

Until then, a `red` pull request that a re-run or branch update does not help stays `red` until its checks change, and you fix it, or the staging branch, yourself.
