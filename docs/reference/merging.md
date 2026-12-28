# Pull request controls

[Back to the operator guide](../../README.md)

## GitHub CI and merging

Choose **Pause PR** on a run’s **Overview** row or on the **Pull requests** tab to stop that PR’s queued and running work. Local CI and mergeCraft stay paused across new commits, activity on other PRs, and worker restarts. Choose **Resume PR** to let the worker evaluate the current revision again. Repositories can also [opt in to pausing GitHub Actions](../github-actions-pause.md).

PR references in the dashboard open the pull request on GitHub in a new tab. In Overview and Run history, choose **Created → Custom period** for a calendar day or inclusive range in your browser’s timezone. The PRs tab offers the same option under **Opened**.

Open **Columns** above any dashboard table to show or hide fields. Overview, Run history and PRs start with their full historical columns. **Compact** narrows these three tables to a shorter set. **Show all** adds every available field, and **Reset** restores that table’s defaults. Your browser remembers each table separately. On a phone, swipe across the table to see more columns.

Hover over a control, column or piece of text for its short hint and explanation. Keyboard focus also shows help on controls. On touch screens, tap **?** in the dashboard or dialog, then tap the item you want explained. Tap **?** again or press **Escape** to leave help.

On the **PRs** tab, a green **✓ Ready to merge** beside the title means GitHub reports a clean, mergeable head with at least one passing check. Other checks must have passed, skipped or finished neutral. Repositories running local CI also require a passing attempt for the current head and base. Watch-only PRs can qualify on their GitHub results alone. Hover or focus the indicator to read its reason. Choose **Filters & sorting → PR status → Ready to merge** to list qualifying pull requests.

The **PRs** view shows two results for each open pull request. **my-ci** is the run on your worker. **GitHub CI** is what GitHub reports for the PR's head commit: GitHub Actions check runs and commit statuses from other integrations, with a link to each. The `my-ci` result this service publishes, and the `local-ci` result it published before the rename, are left out of that column. GitHub CI is display only: it never starts, cancels or changes a local run. It is read with the worker's GitHub login (one GraphQL request per enabled or watched repository, cached for 20 seconds) and covers the 200 most recently updated open PRs of a repository and the first 100 checks of each.

**Merge** asks GitHub to merge the pull request as the worker's GitHub login, using the merge method you choose from those the repository allows. The request names the head commit shown in the dashboard, so GitHub refuses it if the PR has changed since. my-ci does not gate the button: the confirmation lists a local or GitHub result that is not green, and GitHub evaluates the worker account’s effective permissions, including any bypass. Draft PRs and PRs with merge conflicts cannot be merged from the dashboard. The login needs write access to the repository; any authorized dashboard user can merge with it.

### Auto-merge

**Shared automation policy.** Auto-merge and lanes log a warning for `ADMIN` because
GitHub may allow that account to bypass branch protection. Give the worker Write
or remove administrator bypass from repository rules. The manual button above
does not run the automated checks.

For automated merges, including promotion, the checked commit must match the
current same-repository, non-draft head. The method must be enabled. Checks must
be complete with at least one success and no pending or failing results after
applicable exclusions. Required local results must pass. GitHub must report
`MERGEABLE` and either `CLEAN` or `HAS_HOOKS`. An approved clean head can pass,
as can an explicit null decision when no review is required. A missing decision,
`REVIEW_REQUIRED` or `CHANGES_REQUESTED` blocks even an administrator. Agent edits
need a human with write access to approve that exact head. Unknown provenance
blocks automation. Recheck after changes or refusals before retrying.

Auto-merge and lanes fetch candidates independently. Lane rechecks and pagination
add requests. A permanent HTTP 405 can suppress repeat attempts on a head for
five minutes. Respect server retry delays and inspect the logged refusal.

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

Each pass merges at most one pull request per repository. A merge moves the default branch, so the others are checked again against the new tip on the next pass. The merge names the head commit the pass checked (the API's `sha`), so GitHub refuses it if the pull request moved on. Afterwards my-ci reads the pull request back. It records a merge only when GitHub reports the pull request merged. A merge queue may accept the request and merge later, so that pull request stays open and is checked again on the next pass. Auto-merge only merges. It never approves, closes, comments on or reruns a pull request, and GitHub may allow administrators to bypass protection.

Each decision is logged by the worker with the `auto-merge` tag (a merge with the `merge` tag), as `not merged: <reason>` or as the merge; an unchanged refusal is logged once. Find them under **Logs**. The repository card and its Configure dialog show the result of the last pass for each labelled pull request.

Auto-merge uses the GitHub login my-ci already reports with; it needs no new credential. That login needs write access to the repository: **Contents: Read and write** for a fine-grained token, or the `repo` scope for a classic token (what `gh auth login` grants by default). If it lacks that access, the dashboard shows which permission is missing, and no merge is attempted until it is granted on the worker host. my-ci does not change the login itself.

### Merge lanes

**Fixes are opt-in.** Start with fixing disabled. The defaults are three attempts
per PR, USD 2 per attempt and USD 10 per lane per UTC day. The worker meters requests against its supported
model rates and limits output before forwarding. Check the [rate table](../../localci/lane_agent.py)
before enabling a model. Reconcile estimates with provider billing and set a
provider-side spend cap. The worker retains credentials and relays model traffic
for a network-isolated agent. Repository content can still reach the provider.
Disable fixing if rates, relay compatibility or isolation are uncertain.
Verify these controls before using older examples in the lane guide.

For [hourly Dependabot repair](../lanes.md#hourly-dependabot), choose **Repositories → Configure → Lanes → Add lane → Hourly Dependabot**. This option keeps each PR on its existing base. Agent fixes and automatic merging are separately configurable.

A standard lane is a per-repository rule that moves matching pull requests, for example every pull request from `dependabot[bot]` or every one labelled `refactor`, onto a staging branch such as `dep_test`. **A lane retargets pull requests:** the execution worker changes a matching pull request's base from the lane's target branch (by default the default branch) to the staging branch, creates the staging branch at the target's tip when it is missing, and records the pull request only after GitHub reads the new base back. Lanes work on watched-only repositories, never queue a run and never lift the hold on bot pull requests. The login my-ci uses needs **Contents** and **Pull requests: Read and write** (or the `repo` scope). Each routed pull request is then tracked as `waiting`, `red`, `fixing`, `green`, `parked`, `merged` or `released` with a reason, and a green one is merged into the staging branch at the head that was checked, one merge per lane per pass, counted only once GitHub reads it back as merged. Lanes do not support a merge queue on the staging branch yet. A lane's `green.ignore_checks` names checks it does not require. A red pull request is diagnosed: a failure the staging branch shares is reported as the staging branch's, interrupted (cancelled, timed-out) jobs are re-run and a branch behind the staging branch is updated, at most once each per head; a plain failure is never re-run. Re-runs need **Actions: Read and write** too. With `fix.enabled`, an agent in a container without GitHub credentials proposes a fix for a pull request red for its own change, or one pull request against the staging branch for a failure the staging branch causes; the worker computes the change itself, refuses it unless every guard rule holds (workflow files are denied by default), and pushes it as one non-forced commit, within per-attempt, per-pull-request and daily budgets. Keep fixing off until the live check in docs/lanes.md has been run once, and use a dedicated, provider-capped model key for it. With `promote.enabled`, every `promote.every_hours` (default 6) a lane whose staging branch is ahead of its target opens one promotion pull request from a frozen `promote/<staging>-<stamp>` snapshot branch to the target, gated without ignored checks, merged by my-ci only with `promote.auto_merge`, and afterwards brings the staging branch level with the target; **Promote now** is `POST /api/repos/{owner}/{repo}/lanes/{id}/promote`. **Lanes** in the main navigation shows each lane's rule, its routed pull requests by state with their reasons and diagnosis, their re-runs, branch updates and fix attempts, my-ci's own fix pull requests against the staging branch, an open promotion, when the next one is due and why a paused lane was paused, and lets you pause or resume a lane, promote now, retry a parked pull request or release one; these are requests the worker applies at its next pass. Lane rules are edited in **Repositories → Configure → Lanes**. Rules, permissions, a walk-through and the API are in [docs/lanes.md](../lanes.md).

### Watching a repository

**Repositories → Configure → Watch** shows a repository's open and closed PRs and their GitHub CI on the **PRs** page without running anything locally: no runs are queued, nothing new is posted to GitHub, and it needs no workflow or credential. The repository stays disabled, so **Retry** and bulk reruns refuse it; **Merge** still works. Watching a repository that ran checks here cancels its active runs, as disabling does. Choose **Backup CI** to watch PRs and run local checks when the hosted workflow fails to start. Choose **Run local checks** for immediate local scheduling.
