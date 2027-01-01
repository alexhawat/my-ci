# The mergeCraft tab

The mergeCraft tab appears in the dashboard's main navigation only while **Settings →
Integrations → mergeCraft AI review** is on. It is the one place where an operator sees every
repository my-ci knows and opens the hosted mergeCraft editor for one of them. With the add-on
off the link and the view are absent, the address falls back to Overview, and the editor routes
answer `404`.

## What the tab shows

- **Find a repository.** Press Ctrl+K or Cmd+K in the dashboard or a compatible
  editor. If the browser reserves the shortcut or the editor is older, use the dashboard’s
  **Repositories** button. Search by owner or name, narrow the list by mode, and use the
  arrow keys and Enter to open a result. Escape closes the navigator. If you started
  the search in the editor, focus returns there. Clear restores all repositories.
  Stars and recent selections are shortcuts for this dashboard page only. Filtering
  preserves the current editor, including unsaved work.
- **Expand editor.** Hide the dashboard navigation and repository list to give the
  editor more room. Compatible editors can also request this when you expand the graph.
  You can still open **Repositories**. **Exit focus** restores the previous drawer
  state and returns focus to the same draft. With an older dashboard, graph expansion
  stays inside the frame.
- **Control help.** Hover over a control or use Tab to focus it. On a touch screen,
  tap **?** and then a control to read its explanation without activating it. Tap
  **?** again or press Escape to leave help.
- **The repository list.** One row per repository with whether review is on, where its reviewers
  come from (`my-ci pipeline · N reviewers`, `base config`, or `review off`), the failure
  threshold, and the first problem that would block the next review, a missing provider
  credential included. Repositories my-ci only watches, or that are off, appear last and open a
  read-only editor.
- **The editor.** A sandboxed iframe (`sandbox="allow-scripts"`, `referrerpolicy="no-referrer"`)
  that loads `/mergecraft/static/hosted.html` from the same dashboard address. The frame has an
  opaque origin: no dashboard cookie, no session, no network access of its own. It asks the
  dashboard's shell for a fixed set of things and the shell decides every request and confirms
  every write.
- **The state when the editor cannot run.** One panel in place of the frame, with the command
  that fixes it; the repository list stays visible.

## Pipelines with parallel reviewers and per-reviewer options

A stored pipeline can now hold what mergeCraft's roster can. Its reviewers run in
sequence or in parallel (each names one earlier reviewer to run after, or none to run
alongside the other first-level reviewers), and each may carry a lens, a timeout of
60-900 seconds, and a **required** flag. A reviewer that is not required is read only
when `review.rosterRequired` is `marked`; my-ci sets that value when any stored reviewer
is optional.

Every pipeline is edited in the **mergeCraft** tab. The **Configure** dialog no longer has
its own reviewer graph, slot dialog or staged keys: it shows the reviewer summary and
**Edit in mergeCraft** for empty, shape 1 and shape 2 pipelines alike, and a save from the
dialog sends no pipeline keys, so `persist_repo_config` keeps the stored pipeline
unchanged.

Each model slot keeps its own key. my-ci hands a slot its key as an environment variable
named in the roster's `credentialEnv` (`LOCALCI_REVIEW_KEY_<reviewer>_<position>`); the
review image reads it for that attempt only and removes it before a model CLI starts, so
the same model can appear twice with different keys. The retired image patch and its
control file are gone: a run writes `review-config.yaml`, the env file and the bootstrap,
and no `local-review-pipeline` file.

## Where a save goes

The workspace shows the selected repository and two revision labels. **Settings**
identifies the my-ci settings revision. **Base** names the branch and, when available,
the commit used to load the base configuration. Saving settings alone leaves that
base revision unchanged.
The editor tells the dashboard when the current draft has **Unsaved changes**. The
badge and the warnings for leaving, switching repositories and reloading follow that
same signal. For example, turn on an inherited analyzer and reset it. If that was the
only edit, the warning clears. Undo brings it back and Redo clears it again.

If the badge remains after a save, check both destinations below. Saving settings
can leave base edits outstanding, and opening a base pull request can leave settings
unsaved. Check for edits made during the save, wait for validation and correct any
rejected input. An empty diff, a cancelled **Set key** dialog or a revision conflict
does not by itself clear the warning. Return to the draft to finish or reset the
remaining changes before leaving.

Resizing the window or toggling Repositories keeps the editor and undo history mounted.
If a refresh fails while a draft is open, **Return to draft** focuses that same session.
**Reload editor** starts over from the server and asks before discarding unsaved changes.
No draft is saved in browser storage. A closed tab, lost frame or browser crash can lose
unsaved edits. Retrying after session loss starts fresh and never repeats a write.

- **my-ci settings and my-ci reviewers** are stored at once through the same validation and the
  same code path as **Repositories → Configure**, and are refused if the stored settings changed
  since the editor read them.
- **The base config** (`.mergecraft/config.yaml`: roster, lenses, verifier, gates, analyzers,
  policy) is never committed by the tab. my-ci computes its own unified diff from the file at the
  default-branch tip to the edited text, shows that diff, and on confirmation opens one pull
  request on a new `my-ci/reviewers-<8>` branch. my-ci never reads a diff from the frame: a
  request that carries one is refused, and my-ci computes the diff it displays and publishes.
  The dashboard then names the pull request it opened, with a link.
- **A key** typed in the tab goes from the browser to my-ci's existing secret store over the
  dashboard session. It never reaches the editor process and never appears in a message. A
  stored key can only be replaced or deleted; it cannot be read back, and deleting one that a
  saved pipeline uses is refused.

A my-ci settings save applies from the next run or retry (queued runs keep the settings they
were queued with). A base-config change applies only after its pull request merges, because
my-ci reads the base revision.

## Preview and try

The list checks for stored review credentials even before opening a repository. Storing a
credential removes that general warning on refresh. A stored name alone cannot prove that
a provider accepts the key. Structured validation errors show numeric limits for timeout
and token ceiling without forwarding the submitted input to the editor.

- **Preview.** For a chosen open pull request my-ci has stored, the page asks `preview` with the
  draft settings, pipeline and base text. The answer carries `pulls` (the repository's stored open
  pull requests, at most 100, newest first, with number, title, author and labels), the chosen
  pull request's stored `author`, `labels` and `bot` flag (no `paths`), and the skip reason my-ci
  would give for that draft: review off, Dependabot, bot hold while `runBotPrs` is off, or
  `skip-paths-undetermined` when the draft base config has `review.skipWhenOnly` globs. When
  none of the first three applies, the reason is instead the first blocker of the run, such as
  `no-review-credential` when the repository has no stored provider credential. my-ci
  stores no list of changed paths, so the message names the globs and says my-ci decides this
  when the run fetches the diff instead of guessing; `skip-paths` is never answered. The route
  reads the database only: no GitHub call, no secret value, no write and no audit row. The page
  combines the answer with `compute plan`, which shows which reviewers would run, in which order
  and with which first model; `plan` and `catalog` are forwarded through the same compute proxy
  as the other compute names. A number not stored for that repository is `404 unseen-pull`.
  The review image's hosted page accepts this preview reply without a `paths` key; rebuild it
  with `scripts/build_review.sh` and start the editor service again when upgrading from an
  older pin whose page refused it.
- **Try.** The page asks `try` with one pull request number. The shell confirms it natively,
  naming the repository, the pull request number and title from the last preview reply, saying
  that it runs the saved pipeline as an ordinary retry and, when the editor has unsaved work,
  that unsaved changes are not used. The request names the confirmed number; the route accepts
  no draft settings or extra keys. It finds the latest run of that stored pull request and calls
  the same `retry_pull_request_run` as the dashboard's retry route, so the queue, retry budget,
  disabled-repository, pause, eligibility, bot-approval and revision checks are unchanged and
  the new run is an ordinary row in run history. A pull request not stored for the repository
  or with no run is `404 unseen-pull` and creates nothing. Every refusal of the retry passes
  through with its status and sentence. It is limited to one request per repository per 30
  seconds (`429 rate-limited` with `Retry-After`, a window separate from the base-config pull
  request's) and records one `editor_audit` row: action `try`, changed `["pull:<n>"]`, result
  `ok` or `refused:<code>`. On success the reply carries the run id and the page links to it
  through the existing `open` message. Preview and try are never exposed to agent tokens.

## Messages when the editor cannot run

| State | What the tab says |
|-------|-------------------|
| `not-running` | The editor service is not running. Start it on the my-ci host: `docker compose --profile mergecraft up -d editor` |
| `image-too-old` | The review image is older than the editor. Rebuild it with `scripts/build_review.sh`, then start the editor service. |
| `contract-mismatch` | my-ci speaks editor contract N and the review image speaks M. Update my-ci, or rebuild the review image, so that they match. |
| no answer | The editor did not answer. It may still be starting, or the connection was interrupted. **Try again** loads it once more; if it keeps failing, check that the dashboard is open at the address in `LOCALCI_URL`. |

Pipeline and review share one editor session. Back and Forward between those views
keep the selection, unsaved edits and undo history. The dashboard address identifies
the repository. A replacement editor document cannot resume the previous session.

When there are unsaved changes, leaving the repository with Back, Forward, a dashboard
link, a repository switch or **Reload editor** asks for confirmation. Cancel to continue
editing. Cancelling Back or Forward restores the repository address and focuses the
editor. A browser reload uses the browser's own leave warning.

If the frame reloads unexpectedly or disappears, the panel says **The editor session
ended**. It warns that edits cannot be recovered only if the editor had reported unsaved
changes. **Try again** starts a fresh session without repeating a write.

Switching repositories retires the old session, so delayed replies
cannot change the next editor. Selecting an already connected repository keeps the draft intact.

If **Try again** never helps, the usual cause is a dashboard opened under a hostname that is not
`LOCALCI_URL`: the editor allows framing by that one origin only. Open the dashboard through the
address in `LOCALCI_URL` (the same address the rest of the dashboard uses) and reload.

my-ci reads the review image's `org.my-ci.editor-contract` label through the execution worker and
never talks to Docker from the dashboard. After a my-ci update that moves the pinned mergeCraft
revision, rebuild the image with `scripts/build_review.sh` and start the editor service again;
until then the tab shows `image-too-old` and reviews keep running on the old image.

## Links

**Repositories → Configure → mergeCraft** shows the same reviewer summary as the list and an
**Edit in mergeCraft** link, beside the run's review result and on a pull request's row. Each
link opens the tab on that repository. The dialog itself has no reviewer editor.

## What the shell will not do

The frame can only send the contract's fixed message set. The dashboard's shell answers only
those messages, binds every request to the repository it opened (a repository named in a payload
is refused), confirms each write in my-ci's own dialog, and never sends a token, cookie, login or
header to the frame. After the contract 2 handshake, a compatible editor can also
request repository search, expansion or restoration. These actions carry no search text
or keystrokes and make no changes to the repository.

The writes (`save-my-ci`, `save-base`, `set-key` and `try`) answer
`read-only` in a repository my-ci does not run. A second write while one is pending is refused
as `busy`; a refused or cancelled write sends nothing.

The promoted editor still uses contract 2. Cancelling credential setup leaves the draft
intact. Saving review settings and opening a pull request for the base file are separate
confirmations. Finish both if you edited both, or the remaining draft can still trigger
a navigation warning. The shell never applies a template or starts a review on your behalf.
