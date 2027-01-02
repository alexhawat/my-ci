# Repository access and merge control

This repository is public. Public means anyone can read it, fork it, open
issues and open pull requests from a fork. It does not mean anyone can change
it: pushing, merging and reading secrets all require write access, and the only
account with access is the owner.

## Who can do what

| Action | Anyone on GitHub | Owner (`@alexhawat`) |
|--------|------------------|----------------------|
| Read code, fork, open issues | yes | yes |
| Open a pull request | from a fork only | from a branch or a fork |
| Push a branch to this repository | no | yes |
| Push directly to `main` | no | no, once the ruleset is active |
| Merge a pull request | no | yes, when the required checks pass |
| Read or use Actions secrets | no | workflows on branches in this repository |
| Trigger a paid mergeCraft review | no | yes, by opening a pull request from a branch here |

## What the workflows enforce

- **`CI`** (`.github/workflows/ci.yml`) runs on `pull_request` with a read-only
  token and no secrets, so it is safe to run on fork pull requests. It lints
  the workflows (actionlint, zizmor), scans for secrets with gitleaks (a pull
  request's own commits; all of `main`'s history on a push; known false
  positives are listed in `.gitleaksignore`), reviews dependency changes, and runs the Python and JavaScript checks from
  `TESTING.md` when those sources exist. Require the aggregate `CI gate` alongside the checks below.
- **`CodeQL`** (`.github/workflows/codeql.yml`) scans workflows, Python and
  JavaScript, for whichever of them exist on the ref.
- **`mergeCraft`** (`.github/workflows/mergecraft.yml`) reviews pull requests
  with DeepSeek V4.1 Flash on OpenCode Go first. The required `mergeCraft review` check also
  accepts a completed OpenAI Agents SDK backup review after a provider failure.

## How the mergeCraft review is contained

The review runs on `pull_request_target`, which has repository secrets in
scope, so these properties matter:

- **The workflow and its config come from `main`**, not from the pull request.
  A pull request that edits `mergecraft.yml` or `.mergecraft/config.yaml` is
  reviewed by the versions already on `main`; its edits apply from the next
  pull request on.
- **Pull request code is never executed.** `actions/checkout` takes the default
  branch. The Action is pinned by commit SHA and runs with `push: disabled`,
  `shell: disabled` and `analyzers: untrusted-only`.
- **Fork pull requests get no secret and no review.** The same-repo guard
  withholds both provider keys. The `mergeCraft review` check then fails, and merging that
  pull request takes a deliberate owner bypass after a manual read.
- **There is no comment trigger.** Nobody can start a run or hand the reviewer
  a prompt by commenting.
- **The reviewer cannot approve or merge.** `prApproveEnabled` and
  `autoMergeEnabled` are false. It posts comments and a check; the check is
  computed from typed findings, not from what the model says.
- **Each job holds the least token scope it needs.** The wait job can only
  read check-runs. The primary job writes reviews and checks. The SDK job
  can read contents and publish a pull request review.
- **Dependabot pull requests are gated by CI only.** When GitHub identifies
  `dependabot[bot]` as the pull request author, the review jobs are skipped.
  The `mergeCraft review` job still runs and passes with a notice that nothing
  was reviewed, and `CI gate` must still pass.
- **The required job is never skipped.** GitHub counts a skipped required check
  as passing, so `mergeCraft review` runs even when the jobs before it were
  skipped or the run was cancelled. A draft pull request gets a failing
  `mergeCraft review` until it is marked ready and its review completes. A
  cancelled run fails unless its review had already finished.
- **A manual run does not report the required check.** Starting the workflow by
  hand (`workflow_dispatch`) reports `mergeCraft manual review` on the chosen
  branch instead. It fails when the review step fails, but passing it does not
  mean there were no findings. It never counts toward merging.
- **DeepSeek's verdict is final when it reports blockers.** The backup runs
  for same-repository PRs when the OpenCode Go key is absent or the primary
  review fails to produce a verdict because of a provider or runtime error.
  DeepSeek's own approval check and evidence packet still gate completed
  DeepSeek reviews. A policy rejection, conflicting verdicts, or a check-runs
  API error fails the required job.
- **A second OpenCode Go subscription is the last backup.** When OpenAI answers
  with an API error, or no OpenAI key is set, a third job repeats the DeepSeek
  review with `OPENCODE_GO_API_KEY_2`, behind the same approval and coverage
  gates. It never runs after OpenAI reported findings or returned an incomplete
  review; those fail the required job. Without this key the required job fails.
- **The OpenAI backup runs on a fresh GitHub-hosted runner.** It reads the event's
  base and head commits as Git objects and uses the OpenAI Responses API
  through the Agents SDK. The SDK step receives only the OpenAI key. A
  separate step publishes a COMMENT review on the exact head and verifies
  the returned commit. Critical or Major findings, an incomplete review,
  or a publishing failure fail the required job. The review body is also
  available in the job summary.

`trust.selfReview` is `full` in `.mergecraft/config.yaml`. Under
`pull_request_target` mergeCraft treats every run as untrusted otherwise, and
an untrusted run can only conclude `neutral`, which the workflow counts as
blocking. `full` lets a pull request from a branch in this repository reach
`success`. It does not apply to forks.

`review.coverage.onIncomplete` is `inconclusive`. The two DeepSeek paths
require complete recorded changed-line coverage for this exact head before
accepting a fresh approval. A verdict alone cannot establish that coverage.

Distinguish a **successful gate** from a **completed model review**. Besides
the Dependabot exception above, the required job can succeed when every
changed file matches the trusted ignore paths or the base review policy
explicitly skips review. Check the workflow notice and leave approval to
a human in those cases. A skipped job conclusion, a superseded head and a
manual dispatch never qualify as a successful PR gate. Keep
`SKIPPED_REVIEW: fail` for missing review credentials.

## Settings that live outside the tree

These cannot be set from a pull request. Do them once, in this order.

1. **Configure the reviewers.** In Settings → Secrets and variables → Actions,
   set the repository secret `OPENCODE_GO_API_KEY` for DeepSeek and `OPENAI_API_KEY`
   for the backup. Optionally set `OPENCODE_GO_API_KEY_2` for the last backup, to a
   key from another OpenCode Go subscription; a second key from the same
   subscription shares its limits. Use API keys with spend limits. The OpenAI
   backup defaults to
   `openai/gpt-5.6-terra`. To select another OpenAI model available to your
   API project, set the Actions variable `MERGECRAFT_AGENTS_SDK_MODEL`.
2. **Merge the workflows to `main`.** `pull_request_target` only runs the copy
   on the default branch, so the first reviewed pull request is the one opened
   after this lands.
3. **For a new repository only**, use Settings → Rules → Rulesets → New ruleset → Import a
   ruleset → `.github/rulesets/protect-main.json`. It requires a pull request
   for every change to `main`, blocks force pushes and deletion, requires
   resolved review threads, and requires `CI gate`, all three CodeQL checks and `mergeCraft review`
   from GitHub Actions on an up-to-date branch. Pull requests merge with a
   merge commit or a rebase, never a squash; also turn off "Allow squash
   merging" under Settings → General so the merge button does not offer it.
   A merge commit made on GitHub is authored with the email picked in the
   merge dialog, and the release tests fail on any commit on `main` without a
   noreply identity, so merge with your `users.noreply.github.com` address.
   The owner can bypass it, on a pull request only.
4. **Actions → General.**
   - Fork pull request workflows: require approval for all external
     contributors.
   - Workflow permissions: read repository contents only; leave "Allow GitHub
     Actions to create and approve pull requests" off.
5. **Advanced Security.** Turn on the dependency graph, secret scanning with
   push protection, Dependabot alerts and private vulnerability reporting.
   `CI (dependency review)` needs the dependency graph: while it is off, the
   job fails with `403 Forbidden` and `CI gate` fails on every pull request.
6. **Commit email privacy (account setting, not repository).** Under your GitHub
   account's Settings → Emails, turn on "Keep my email addresses private" and
   "Block command line pushes that expose my email". Merges and edits made through
   the web interface, and the test-merge commit CI checks out for every pull
   request, are authored with the account's email. `CI (python)` runs a release
   test that fails on any commit whose author or committer is not a GitHub noreply
   address, so with the setting off every pull request fails the gate. The test
   names the commit, never the address.

## What this does not cover

- **A merge queue is not supported as is.** Neither workflow runs on
  `merge_group`. `mergeCraft review` only runs on `pull_request_target`, so it
  could never report on a merge-group ref and the queue would wait forever.
  Before turning on a merge queue for `main`, add `merge_group` to `CI` and a
  pass-through job that reports `mergeCraft review` for merge groups.

- **A required check is matched by name.** A pull request that adds a workflow
  with a job called `CI gate` or `mergeCraft review` can report that name. Only
  the owner can merge, so read workflow changes in any pull request you did not
  write before merging it, and approve fork workflow runs only after looking at
  the diff.
- **Nobody approves the owner's pull requests.** With one account there is no
  second human reviewer; the ruleset requires zero approvals for that reason.
  mergeCraft handles this in its own repository with a second code-owner
  account. If a collaborator is added here, raise the approval count to 1 and
  turn on code-owner review.
- **Write access is the real boundary.** Anyone later given write access can
  push a branch whose workflow reads repository secrets. Moving the API key
  into an environment restricted to `main` would close that.

## Verify existing main protections

With read access and an authenticated GitHub CLI, run these from the
repository root. The first command checks effective strictness, context
names and GitHub Actions app IDs on `main`. The second also compares the
checked-in template and three PR samples. Both commands are read-only.

```sh
python3 scripts/check_ci_readiness.py --rules-only
python3 scripts/check_ci_readiness.py --prs "$ORDINARY" "$DOCS" "$PROMOTION"
```

Supply three distinct, non-draft, same-repository PR numbers in this order.

| Sample | Target | Required successful jobs |
|---|---|---|
| Code change | `test` | `CI gate`, `CodeQL (actions)`, `CodeQL (python)`, `CodeQL (javascript-typescript)` |
| Docs only (all files under `docs/` or ending in `.md`) | `test` | Same four |
| Promotion from `test` | `main` | Same four plus `mergeCraft review` |

For each job require a single completed success from GitHub Actions
(app 15368) on the PR head. The check suite must belong to a run of the
expected workflow on that PR. CI and CodeQL use `pull_request`, mergeCraft
uses `pull_request_target`. Neither a push on the same SHA nor
`mergeCraft manual review` counts. A passing policy report verifies
these jobs, including any explicit exceptions above. It grants no merge
authorization and does not attest to model output.

Capture while GitHub still returns PR associations. The live checker reads
each PR again after collecting evidence. A changed head, branch or draft
state, missing association data, incomplete pages or denied access can leave
the policy unknown. Obtain fresh samples when this happens. Record the PR
numbers and head SHAs with the report. Never infer a pass from job names alone.

### Offline replay and runtime evidence

Replace `--prs` and its arguments with `--policy policy.json` for a redacted
snapshot. Keep `rules` as an array of effective branch rule pages. Each of
`ordinary`, `docs` and `promotion` now holds the following fields, as shown
in [the sample fixture](../tests/test_audit_ci_readiness.py).

- `pr` contains the number, draft flag, head SHA, head ref, head repo full
  name and base ref. For PRs into test include `changed_files` and supply
  `files` as pages of filename records.
- `runs` contains Actions run pages with `total_count` and `workflow_runs`.
  Preserve the event, workflow path, head SHA, head branch, check suite ID
  and PR associations (number, base ref and head SHA).
- `jobs` contains check-run pages from the latest filter with `total_count`
  and `check_runs`. Preserve the name, app ID, suite ID, head SHA, status
  and conclusion. Use the same synthetic IDs and revisions across records.

Old name-only snapshots cannot establish a conclusion and return unknown.
The policy command alone reports `smoke: not requested`. Append
`--smoke receipt.json` to `--prs` or `--policy` to check the independent
[smoke receipt](runtime-smoke.md) too. Any failed or unknown requested
check returns nonzero. A policy pass alone leaves the runtime gate open.

### Operator changes

Only an authorized operator should export the complete current ruleset
27554405 to private storage, review its enforcement, targets, approvals and
bypass actors, and compare the export again immediately before editing.
Stop on drift. Preserve both current checks, strictness, any stronger policy
and all unrelated settings. Add only these required checks from GitHub
Actions (integration ID 15368) if still absent.

```diff
+ CodeQL (actions)
+ CodeQL (python)
+ CodeQL (javascript-typescript)
```

Never import the template over an existing policy. Read effective rules
again, compare with the reviewed delta and demonstrate a blocked and a
passing PR without bypass. Record links and head SHAs. If anything else
changed, halt promotion, review the export against concurrent edits,
restore the affected settings and repeat both checks.
