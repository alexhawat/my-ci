# Test plan — the mergeCraft tab

Historical results below describe the original build. For the current contract, see
[tests/test_editor_model.py](../../tests/test_editor_model.py) and run the [project checks](../../README.md#development).

**Plan:** 0004 · **Spec:** §7, §11 · **Friend spec:** §5.1, §5.2 · **Owner:** `test-creator`

The suite was written before W2–W5 and is red until those waves land. This is the
contract-to-test map. Node tests drive the pure view model and shell with a fake window;
the markup tests read the served files; the browser gate serves the genuine static files,
a stub frame page and the synthetic editor API, and every state-changing request ends at
the fixture.

All values are synthetic (`example/atlas`, `OPENAI_API_KEY`, `sk-live-secret`). No test
contacts github.com, starts Docker, or reads `LOCALCI_TOKEN_FILE`. The stub frame is
`tests/browser/mergecraft-frame.html` / `mergecraft-frame.js`, served at
`/mergecraft/static/hosted.html` with friend spec §4 headers; the browser spec sets
`window.__mergecraftScenario` with `addInitScript` and reads the shell's replies from the
frame's `MERGE_REPLY` console lines.

## Where things are

| Path | What |
|------|------|
| `tests/test_navigation.mjs` | `routeFrom`/`routeHref` with `repo` and the destination |
| `tests/test_editor_list.mjs` | `editorRows`/`reviewersSentence` and the row view model |
| `tests/test_editor_shell.mjs` | the shell: acceptance, binding, compute, writes, keys, open, dirty |
| `tests/test_dashboard_markup.py` | nav link, section, key dialog, confirmation `<pre>`, Configure summary, no static iframe |
| `tests/browser/mergecraft.spec.cjs` | the done-when scenario, panels, hostile cases, links, add-on off |
| `tests/browser/mergecraft-frame.html`, `mergecraft-frame.js` | the scripted stub frame |
| `tests/browser/fixture.cjs` | `editor` fixture data, `GET /api/editor/v1…`, editor writes, the frame files |

## Contracts → tests

### §7.1 navigation and gating (D1)

| Contract | Test | Observable |
|----------|------|------------|
| `mergecraft` after Lanes | `test_navigation.mjs` first test | `destinations` key order and label |
| `routeFrom` returns `repo` only for `owner/name` | second test | path, space, second slash, traversal, dot name → `null`; `%2F` round-trip |
| `routeHref` round-trips `repo` and keeps `run` | third test | query string and `routeFrom` |
| The link is after Lanes, the section hidden | `test_dashboard_markup.py` nav/section tests | served markup |
| Add-on off → Overview, no editor request | browser add-on-off test | heading, hidden section, no `/api/editor/` or `/mergecraft/` request |

### §7.2 the repository list (D2)

| Contract | Test | Observable |
|----------|------|------------|
| Reviewed first, then watch, run-without-review, off | `test_editor_list.mjs` order test | row order; empty list |
| Three sentences, singular and plural | `::test_the_three_reviewer_sentences…` | `my-ci pipeline · 1 reviewer` / `2 reviewers` / `base config` / `review off` |
| Threshold label, first blocker, read-only | `::test_each_row_carries…` | `reviewThresholdLabel` output; `blockers[0]`; watch/off read-only |
| Input not mutated | `::test_editorRows_leaves_the_input_untouched` | deep equality |

### §7.3 the shell (D3–D12)

| Contract | Test | Observable |
|----------|------|------------|
| Another source/origin/envelope dropped | `test_editor_shell.mjs` acceptance test | zero replies, zero calls |
| Unknown type | `::an unknown type…` | `unknown-type` |
| `ready` contract/theme/repo/readOnly | `::ready answers…` | payload; `readOnly` true/false |
| Contract 2 | `::another contract number…` | `contract-mismatch`, both numbers |
| Exact payload keys | `::ready refuses…`, `::a repository, owner…` | `bad-payload`, zero calls |
| `load`/`effective` bind the shell repository | `::load and effective…` | GET/POST to `/editor/v1/repos/example/atlas` |
| Seven compute names, stage-schema body | `::the seven compute names…` | POST to each route; `{"id":"my-ci"}` |
| `meta`, `plan`, `../x`, uppercase refused | `::compute refuses names…` | `bad-payload`, zero calls |
| `save-my-ci` confirmation and one PUT | `::save-my-ci confirms…` | details + PUT body without `summary` |
| `save-base` dry run, then the same body | `::save-base shows…` | two POSTs, `dryRun` true/false, identical fields |
| Frame `diff` key refused | `::save-base refuses a diff key…` | `bad-payload`, no call, no dialog |
| Cancel after dry run | `::cancelling the save-base…` | one POST, `cancelled` |
| Dry-run refusal | `::a refused dry run…` | code and message, no dialog |
| Stale real write | `::a stale refusal…` | `stale` |
| Busy during a write | `::a second write…` | `busy`; dry run counts |
| Read-only writes | `::a read-only shell…` | `read-only`, zero calls |
| Plain-string details | `::summary lines and the returned diff…` | `typeof details === 'string'` |
| `set-key` validation | `::set-key refuses…` | `bad-payload`, no dialog |
| `set-key` store → audit → reply | `::set-key stores…` | secrets body, key-audit body, `{stored:true}`, value absent from replies |
| Cancel key | `::cancelling the key dialog…` | `{stored:false}`, no write |
| `open` targets and run id | `::open validates…` | run 32-hex; id ignored for configure/docs; unknown → `bad-payload` |
| `dirty` | `::dirty sets and clears…` | `shell.dirty` |
| Reply envelope and target | `::every reply…` | `"*"` and only D6 keys |

### §7.3–§7.4 the browser behaviour (D8, D13–D15, D17)

| Contract | Test | Observable |
|----------|------|------------|
| Done-when list + frame, both schemes | `mergecraft.spec.cjs` first test | list text, four frame attributes exactly, frame body, contrast ≥ 4.5 |
| `save-my-ci` confirm/cancel | spec tests | one PUT on confirm; none on cancel; `<pre>` text |
| `save-base` dry run → real | spec test | two POSTs with the same body and `dryRun` flipped |
| Hostile `diff`, foreign repo, second frame | spec tests | `bad-payload`, no relay request, no reply from the attacker |
| Keys | spec tests | secrets + key-audit; value not in replies; `GITHUB_TOKEN` refused |
| Markup in summary/diff | spec tests | text in `<pre>`, no `img` element |
| Read-only watch row | spec test | banner, `readOnly:true`, `read-only`, no request |
| Three state panels + no-answer | spec tests | text, `<code>` command, list still shown, no frame |
| Dirty guard | spec test | `Leave the editor` on nav and Back; cancel keeps the tab |
| Links from Configure, PR row, run detail | spec tests | summary text and `?view=mergecraft&repo=example%2Fatlas` |
| Add-on off | spec test | Overview, hidden tab, no request |

### §11 documents (W5.2)

`docs/mergecraft-tab.md`, `README.md`, `SECURITY.md`, `docs/agent-access.md` are read in WV;
this suite does not assert prose.

## Baseline (W1, before implementation)

The new node tests fail because `editor-list.mjs` and `editor-shell.mjs` do not exist, the
navigation tests fail on the missing `mergecraft` destination and `repo` return, the markup
tests fail on the missing elements, and the browser spec fails because the tab is not built.
The existing suite is otherwise unchanged and green.
