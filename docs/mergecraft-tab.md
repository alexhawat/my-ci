# The mergeCraft tab

The mergeCraft tab appears in the dashboard's main navigation only while **Settings →
Integrations → mergeCraft AI review** is on. It is the one place where an operator sees every
repository my-ci knows and opens the hosted mergeCraft editor for one of them. With the add-on
off the link and the view are absent, the address falls back to Overview, and the editor routes
answer `404`.

## What the tab shows

- **The repository list.** One row per repository with whether review is on, where its reviewers
  come from (`my-ci pipeline · N reviewers`, `base config`, or `review off`), the failure
  threshold, and the first problem that would block the next review. Repositories my-ci only
  watches, or that are off, appear last and open a read-only editor.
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

The **Configure** dialog's chain editor still edits only pipelines it can express in the
old shape: reviewers in sequence, with no lens, required, and the default timeout and
names. A stored pipeline with anything else is shown as a summary with **Edit in
mergeCraft** instead of the graph, and a repository save from that dialog leaves the
stored pipeline unchanged. Edit those pipelines in the tab.

Each model slot keeps its own key. my-ci hands a slot its key as an environment variable
named in the roster's `credentialEnv` (`LOCALCI_REVIEW_KEY_<reviewer>_<position>`); the
review image reads it for that attempt only and removes it before a model CLI starts, so
the same model can appear twice with different keys. The retired image patch and its
control file are gone: a run writes `review-config.yaml`, the env file and the bootstrap,
and no `local-review-pipeline` file.

## Where a save goes

- **my-ci settings and my-ci reviewers** are stored at once through the same validation and the
  same code path as **Repositories → Configure**, and are refused if the stored settings changed
  since the editor read them.
- **The base config** (`.mergecraft/config.yaml`: roster, lenses, verifier, gates, analyzers,
  policy) is never committed by the tab. my-ci computes its own unified diff from the file at the
  default-branch tip to the edited text, shows that diff, and on confirmation opens one pull
  request on a new `my-ci/reviewers-<8>` branch. my-ci never reads a diff from the frame: a
  request that carries one is refused, and my-ci computes the diff it displays and publishes.
- **A key** typed in the tab goes from the browser to my-ci's existing secret store over the
  dashboard session. It never reaches the editor process and never appears in a message. A
  stored key can only be replaced or deleted; it cannot be read back, and deleting one that a
  saved pipeline uses is refused.

A my-ci settings save applies from the next run or retry (queued runs keep the settings they
were queued with). A base-config change applies only after its pull request merges, because
my-ci reads the base revision.

## Messages when the editor cannot run

| State | What the tab says |
|-------|-------------------|
| `not-running` | The editor service is not running. Start it on the my-ci host: `docker compose --profile mergecraft up -d editor` |
| `image-too-old` | The review image is older than the editor. Rebuild it with `scripts/build_review.sh`, then start the editor service. |
| `contract-mismatch` | my-ci speaks editor contract N and the review image speaks M. Update my-ci, or rebuild the review image, so that they match. |
| no answer | The editor did not answer. It can be framed only from the address in `LOCALCI_URL`; open the dashboard through that address. |

The last panel is the usual symptom of opening the dashboard under a hostname that is not
`LOCALCI_URL`: the editor allows framing by that one origin only. Open the dashboard through the
address in `LOCALCI_URL` (the same address the rest of the dashboard uses) and reload.

my-ci reads the review image's `org.my-ci.editor-contract` label through the execution worker and
never talks to Docker from the dashboard. After a my-ci update that moves the pinned mergeCraft
revision, rebuild the image with `scripts/build_review.sh` and start the editor service again;
until then the tab shows `image-too-old` and reviews keep running on the old image.

## Links

**Repositories → Configure → mergeCraft** shows the same reviewer summary as the list and an
**Edit in mergeCraft** link, beside the run's review result and on a pull request's row. Each
link opens the tab on that repository.

## What the shell will not do

The frame can only send the contract's fixed message set. The dashboard's shell answers only
those messages, binds every request to the repository it opened (a repository named in a payload
is refused), confirms each write in my-ci's own dialog, and never sends a token, cookie, login or
header to the frame. The three writes answer `read-only` in a repository my-ci does not run. A
second write while one is pending is refused as `busy`.
