# Merge lanes

A **lane** is a per-repository rule that collects matching pull requests on a staging branch instead of the main branch. For example, a lane can take every pull request opened by `dependabot[bot]`, and every pull request labelled `refactor`, and move them onto a branch named `dep_test`.

**A lane retargets pull requests.** When a matching pull request targets the lane's target branch, my-ci changes that pull request's base branch to the staging branch on GitHub. Nothing else about a lane acts yet: checking, fixing, merging into the staging branch and promoting the staging branch are stored with the lane but **not active yet** (see [What is not active yet](#what-is-not-active-yet)).

**Lanes work on watched-only repositories.** A repository needs to be either run locally or watched (**Repositories → Configure → Watch**). A lane never queues a run, and never lifts the hold on pull requests opened by bots.

## How routing works

The execution worker checks every repository that has an enabled lane that is not paused. It does so every **lane interval** (default 60 seconds, 30–3600). On each pass it reads the repository's open pull requests from GitHub once, with the same query auto-merge uses (auto-merge makes its own read, so a repository using both is read twice per interval). Then, for each open pull request that is not a draft, comes from the same repository (not a fork), matches a lane, and has not been routed before:

- If it targets the lane's target branch, my-ci first reads the pull request again and sends nothing if it has since moved to another base, become a draft, been closed or received a new head. Otherwise it asks GitHub to change its base to the staging branch, then reads the pull request back. It records the pull request as `waiting` only when GitHub reports the new base. A change GitHub refuses (HTTP 422, or HTTP 403 or 404 that is not a rate limit), or one GitHub does not report afterwards, is recorded as `not routed` with the reason and is not sent again until the pull request gets a new head, the lane's rule changes, or 24 hours have passed; the reason stays in the lane's result meanwhile. A transient failure is not remembered, and the next pass tries again: a server error, HTTP 401, HTTP 429 or a rate-limited HTTP 403 is recorded as `not routed` for that pass, and a network error as the repository's error for that pass. When the change went through but the read-back failed, the reason says so, and the next pass records the pull request without sending anything.
- If it already targets the staging branch (its author, or Dependabot's `target-branch`, put it there), it is recorded as `waiting`, and nothing is sent to GitHub.
- If it targets any other branch, it is left alone.

Before the first retarget, my-ci checks that the staging branch exists. When it does not exist and the lane's **create branch** option is on (the default), my-ci creates it at the target branch's current tip and reads it back. With the option off, the lane records `staging branch <name> does not exist` and routes nothing.

A routed pull request that stops matching (for example, its label was removed), or whose base someone changed away from the staging branch, becomes `released`. my-ci never moves it back, and a released pull request is not routed again.

A lane whose staging branch is its target branch routes nothing. When the target is left empty, the target is the repository's default branch, so a staging branch named like the default branch is refused when the lane runs.

A paused lane does nothing and leaves its routed pull requests as they are. A disabled lane never matches. A routed pull request stays with its own lane as long as that lane's matchers hold, even when a lane listed above it matches it too. A paused lane still counts for "first lane that matches", so a new pull request that a paused lane matches is not routed by a lane listed below it.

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
| `paused` | `false` | A paused lane does nothing. |
| `staging_branch` | required | Where routed pull requests go. A valid git branch name, at most 100 characters, unique in the repository. Names starting with `promote/` or `lane-fix/` are reserved for my-ci. |
| `target_branch` | `""` | The branch pull requests are moved away from. Empty means the repository's default branch. Must differ from the staging branch. |
| `create_branch` | `true` | Create a missing staging branch at the target's tip. |
| `match` | required | 1 to 8 matchers. A pull request matches the lane when **any** matcher holds. |
| `green`, `merge`, `fix`, `promote` | see below | Stored and validated; not active yet. |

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

Lanes use the GitHub login my-ci already reports with; they need no new credential. That login needs write access to the repository: **Contents: Read and write** and **Pull requests: Read and write** for a fine-grained token, or the `repo` scope for a classic token. Without it, the lane records which access GitHub reports and sends nothing. Grant it to that login on the worker host; my-ci does not add credentials. Retargeting is never attempted for a pull request from a fork.

## Results and settings

Each decision is logged by the worker with the `lanes` tag; an unchanged message is logged once. Find them under **Logs**.

- `GET /api/lanes` lists every repository that has lanes: its lanes, the result of the last pass (per lane: an error, the routed pull requests counted by state, and the pull requests that were not routed, with the reason), and the routed pull requests.
- `GET /api/lanes/settings` and `PUT /api/lanes/settings` read and set `interval_seconds`.

## What is not active yet

These sections are accepted and stored so that saved lanes keep their settings, but my-ci does not act on them yet:

| Section | Fields and defaults | Planned behaviour |
|---|---|---|
| `green` | `ignore_checks: []` (at most 30) | Check names a routed pull request does not need to pass. |
| `merge` | `method: "squash"` (`merge`, `squash` or `rebase`), `delete_branch: true` | Merge a green pull request into the staging branch. |
| `fix` | `enabled: false`, `max_attempts: 3` (1–5), `max_usd_per_attempt: 2.0` (0.1–5), `daily_usd: 10.0` (0–100), `deny_paths: [".github/workflows/"]`, `max_files: 30` (1–100), `max_bytes: 200000` (1–1000000), `base_wide_threshold: 3` (2–20) | Diagnose a red pull request and let an agent propose a fix. |
| `promote` | `enabled: false`, `every_hours: 6` (1–168), `method: "merge"` (`merge`, `squash` or `rebase`), `auto_merge: false` | Open a pull request from the staging branch to the target branch. |

Until then, routed pull requests stay `waiting` on the staging branch, and you merge and promote them yourself.
