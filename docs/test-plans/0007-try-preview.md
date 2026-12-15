# Test plan — preview and try; retire the dialog's own editor (plan 0007)

**Plan:** 0007 · **Spec:** `.ignorelocal/specs/0001-editor-in-my-ci.md` §3, §6, §7.5, §9, §11 · **Owner:** `test-creator`

The suite was written in W1 before W2–W4. Python tests for later waves carry non-strict
`xfail(reason="green after Wn: …")`; node tests use `test.skip(… [green after Wn])`; browser
tests use `test.skip(… [green after Wn])`. The full body and assertions stay in every test.
All values are synthetic (`o/r`, `example/atlas`, `octocat`, `fixture-only-*`). No test
contacts github.com, starts Docker, reads `LOCALCI_TOKEN_FILE` or calls a real `try`.

## Where things are

| Path | What |
|------|------|
| `tests/test_editor_preview.py` | pure `skip_decision` per code/order and the `POST …/preview` route |
| `tests/test_editor_try.py` | `POST …/try`, latest-run retry, refusals equal to `POST /api/runs/{rid}/retry`, audit and limiter |
| `tests/test_editor_shell.mjs` | shell `preview`, `try` confirmation/cancel/busy/read-only/dirty, `plan`/`catalog`, new key value never in a message |
| `tests/test_editor_proxy.py` | `compute plan` and `compute catalog` recorded upstream paths and headers |
| `tests/test_editor_contract.py` | `my-ci/preview.json` and `my-ci/try.json` regenerate equal to the live API |
| `tests/test_editor_dialog_replacement.py` | every retired-dialog capability through `PUT …/review` |
| `tests/test_dashboard_markup.py` | removed dialog editor ids/help/styles/module; base-credentials sentence |
| `tests/test_settings_and_sources.py` | `review_key_updates` deprecation answer and warning (D10) |
| `tests/browser/{mergecraft,repositories,context-help}.spec.cjs`, `mergecraft-frame.js`, `fixture.cjs` | stub-frame pipeline edits save, try accept/cancel, Configure summary/link and retired editor |

## Contracts → tests

### Preview (W1.1, D3–D5)

Invocation: direct call of `localci.editor_preview.skip_decision(settings=…, base_text=…, pull=…)`
and `POST /api/editor/v1/repos/o/r/preview` through the real dashboard app with
`BasePullGitHub` recording every transport call.

| Contract | Test | Observable |
|----------|------|------------|
| Order review-off → dependabot → bot-hold → skip paths | `test_editor_preview.py::test_review_off_is_the_first_reason_and_uses_its_own_sentence`, `::test_review_off_wins_over_dependabot_and_bot_hold`, `::test_dependabot_wins_over_bot_hold_and_run_bot_prs_does_not_lift_it` | exact code and message (`"mergeCraft review is off for this repository"`, `"Dependabot PR: mergeCraft review is disabled"`, `BOT_HOLD`) |
| `runBotPrs` lifts bot-hold but not dependabot | `::test_run_bot_prs_true_lifts_bot_hold_but_not_dependabot` | `None` for a bot PR, still `dependabot` |
| Globs → `skip-paths-undetermined` with globs and sentence; never `skip-paths` | `::test_skip_globs_answer_skip_paths_undetermined_with_the_globs_and_sentence`, `::test_skip_paths_is_never_answered_in_this_plan` | code, globs and `"my-ci decides this when the run fetches the diff"` in the message; no `skip-paths` answer |
| No reason → `None` | `::test_no_globs_and_no_other_reason_answers_none` | `None` for null and non-glob base text |
| Malformed base text → blocker sentence | `::test_a_malformed_draft_base_text_uses_the_invalid_base_config_blocker_sentence` | code `invalid-base-config` and `effective_review_config` blocker message |
| `pulls` at most 100, newest first, four exact keys | `::test_pulls_are_capped_at_100_newest_first_with_exactly_four_keys` | 100 items, `number/title/author/labels` only, closed and other-repository PRs absent |
| `pull` exactly `author/labels/bot`, no `paths` | `::test_pull_is_the_stored_author_labels_and_bot_flag_without_paths`, `::test_a_bot_pull_answers_the_bot_flag_and_the_skip_reason` | exact keys; bot flag; skip reason |
| Draft settings/base drive the skip answer | `::test_the_route_previews_the_draft_settings_and_base_text` | review-off, globs and `runBotPrs` answers |
| Unknown or other-repository pull 404 `unseen-pull` | `::test_an_unknown_pull_number_is_404_unseen_pull`, `::test_another_repositorys_pull_number_is_404_for_this_repository` | 404 code and detail; other repo's number works only there |
| Body model failure 422 `invalid` | `::test_a_body_outside_the_shape_is_422_invalid` | 422, no GitHub call, no audit row |
| Database only: zero GitHub requests, no audit row | all route tests above | `BasePullGitHub.requests == []`, `editor_audit("o/r") == []` |
| Off absent; agent token refused | `::test_with_the_add_on_off_the_preview_route_is_absent`, `::test_an_agent_bearer_token_does_not_reach_preview` | same body as unknown path; 401 with no call |

### Try (W1.2, D6–D7)

Invocation: `POST /api/editor/v1/repos/o/r/try` through the real dashboard app with
`TryGitHub` recording `GET pulls/{n}` and resolving the base tip. Every refusal is compared
on two identical harnesses with `POST /api/runs/{rid}/retry`.

| Contract | Test | Observable |
|----------|------|------------|
| Done-when: `{"pull": 7}` → `{"run": new}`; new row is a retry of latest revision; audit `try`/`[\"pull:7\"]`/`ok` | `test_editor_try.py::test_try_retries_the_latest_run_and_audits_ok` | 200 `{run}`; new queued row attempt 2 on the same head/base; one audit row `try`, `["pull:7"]`, `ok`, actor; one pull read |
| Latest run when two exist | `::test_try_uses_the_latest_run_when_two_exist` | 200 on the bot revision matching the newest run; older revision ignored |
| Absent from `prs` or no run → 404 `unseen-pull`, creates nothing | `::test_a_pull_request_with_no_run_is_404_unseen_pull_and_creates_nothing`, `::test_a_pull_request_absent_from_prs_is_404_unseen_pull_and_creates_nothing` | 404 code; no new run; zero GitHub calls; audit `refused:unseen-pull` |
| Disabled repository refusal | `::test_disabled_repository_refusal_matches_the_retry_route` | 400 same text as retry route; try code `refused`; audit `refused:refused` |
| Paused PR refusal | `::test_paused_pull_request_refusal_matches_the_retry_route` | 409 same text |
| Retry limit refusal | `::test_retry_limit_refusal_matches_the_retry_route` | 409 same `RetryLimitReached` text |
| Revision changed refusal | `::test_revision_changed_refusal_matches_the_retry_route` | 409 same bot revision text |
| Bot-held latest run approved and queued like retry | `::test_a_bot_held_run_is_approved_by_try_and_queued_like_retry` | old row stays blocked with `BOT_HOLD`; new row queued, identical to retry route |
| Extra/invalid body key 422 | `::test_an_extra_or_invalid_body_key_is_422_invalid` (5 cases) | 422 `invalid`; no run, no GitHub call, no audit row |
| Limiter 429 `Retry-After`, body-valid counting, own window separate from base-pull | `::test_the_try_limiter_answers_429_with_retry_after_and_counts_only_valid_bodies`, `::test_the_try_window_is_separate_from_base_pulls_window` | 429 `rate-limited`, `Retry-After` 30 then 20, rows `ok`/`refused:rate-limited`/`ok`; base-pull and try each have their own 429 |
| CSRF and origin required | `::test_a_try_with_the_wrong_origin_is_403_and_touches_nothing`, `::test_a_try_without_an_origin_is_refused_like_every_dashboard_route`, `::test_a_try_without_the_csrf_token_is_refused_before_the_route`, `::test_a_try_with_a_valid_session_csrf_and_origin_succeeds` | 403 before route; valid session reaches 200 |
| Off absent; not on agent API | `::test_with_the_add_on_off_the_try_route_is_absent`, `::test_try_is_not_mounted_on_the_agent_api` | 404 same body as unknown path; 404 agent path |

### Shell, proxy, recordings (W1.3, D2, D7a, D8)

| Contract | Test | Observable |
|----------|------|------------|
| `preview` uses the opened repository and exact body | `tests/test_editor_shell.mjs` preview test | POST `/editor/v1/repos/example/atlas/preview`, body exactly `{pull,settings,pipeline,baseText}` |
| Payload binding and non-integer pull refused before a request | shell preview and try validation tests | `bad-payload`, zero calls, no confirmation |
| `try`: native confirmation names repo, PR number/title from last preview, retry sentence, dirty sentence | shell try confirm + dirty tests; `tests/browser/mergecraft.spec.cjs::the stub frame preview then try confirms natively and posts once on accept` | details string; one POST `/try` `{"pull":7}` on accept |
| `try` cancel sends nothing and replies `cancelled` | shell try cancel test; browser cancel test | no POST; error code `cancelled` |
| `try` busy during pending write; read-only refuses both without a dialog | shell try busy/read-only test | `busy` / `read-only`, no extra confirmation, no call |
| `compute` forwards `plan` and `catalog`; unknown name still refused | shell plan/catalog test; `tests/test_editor_proxy.py::test_plan_and_catalog_reach_their_recorded_upstream_paths` | POST to `/api/hosted/plan` and `/api/hosted/catalog` with token and only `Content-Type`; recorded answer body; unknown → `bad-payload` |
| Recordings regenerate equal | `tests/test_editor_contract.py::test_the_preview_recording_equals_the_live_answer`, `::test_the_try_recording_equals_the_live_answer` | live JSON equals `my-ci/preview.json` and `my-ci/try.json` |

### Retired dialog replacement coverage (W1.4, D9, D11a)

`tests/test_editor_dialog_replacement.py` drives `PUT /api/editor/v1/repos/o/r/review` through
the real dashboard app. mergeCraft page-model test names are recorded from pinned
`mergeCraft@c10cf8d` (also on `main`).

| Removed capability | my-ci replacement test | mergeCraft page-model test(s) |
|--------------------|------------------------|-------------------------------|
| Add reviewer | `test_editor_dialog_replacement.py::test_put_review_accepts_an_added_reviewer` | `tests/friend/js/hosted-model.test.js` "pipeline.add inserts a chain at the index"; `hosted-model-v2.test.js` "pipeline.add gives the new reviewer a positional name and no predecessor" |
| Add backup up to three | `::test_put_review_accepts_up_to_three_slots_and_refuses_four` | `hosted-model.test.js` "slot.set replaces a slot and appends a backup at the chain length"; `my-ci-panel.test.js` "the add backup button is disabled at three slots", "a slot is logged only when label, model and credential are all filled" |
| Edit label / model / credential | `::test_put_review_accepts_an_edited_label_model_and_credential` | `hosted-model.test.js` "slot.set replaces a slot and appends a backup at the chain length"; `hosted-model-v2.test.js` "pipeline.set writes each key on a three reviewer draft"; `my-ci-panel.test.js` "a my-ci reviewer named security is edited by name in a reordered pipeline" |
| Reorder reviewers | `::test_put_review_accepts_reordered_reviewers` | `hosted-model.test.js` "pipeline.remove and pipeline.move reorder the chains"; `hosted-model-v2.test.js` "a move that would put a reviewer before its predecessor is refused" |
| Move a slot between reviewers | `::test_put_review_accepts_a_reviewer_with_two_slots_and_a_slot_moved_between_reviewers` | `hosted-model.test.js` "each pipeline operation returns a new list and leaves its input unchanged", "slot.remove and slot.move act inside one chain" |
| Remove a slot | `::test_put_review_accepts_a_removed_slot` | `hosted-model.test.js` "slot.remove and slot.move act inside one chain" |
| 16-reviewer cap | `::test_put_review_accepts_sixteen_reviewers_and_refuses_seventeen` | `my-ci-panel.test.js` "the add buttons are disabled at sixteen reviewers"; `hosted-model.test.js` "the pipeline limits match the contract models" |
| Duplicate `(model, credential)` refusal | `::test_put_review_refuses_duplicate_model_and_credential_in_one_chain` | my-ci-side validation (no duplicate-key page-model rule in mergeCraft; `my-ci-panel.test.js` add form and `hosted-model.test.js` slot tests keep distinct positions) |
| Entering a new key without value in a message | `tests/test_editor_shell.mjs::a new key stored from the frame never has its value in any reply` | `hosted-save.test.js` "each missing key has one Set key button and set-key carries only the name"; `credentials.test.js` "the key field is a password field with autocomplete off" |
| Stub-frame add/reorder/remove saved through `save-my-ci` | `tests/browser/mergecraft.spec.cjs::the stub frame add, reorder and remove edits save through save-my-ci` | same page-model tests above |
| Stub-frame `try` accept and cancel | `tests/browser/mergecraft.spec.cjs::the stub frame preview then try confirms natively and posts once on accept`, `::cancelling the stub frame try sends nothing and replies cancelled` | `hosted-model-v2.test.js` "checkReply accepts the preview and try replies and refuses an extra key", "try and preview are not on the same timeout"; `hosted-e2e.driver.js` preview/try session |

### Dialog removal and deprecation (W1.5, D9–D11)

| Contract | Test | Observable |
|----------|------|------------|
| Removed ids, heading, `pipeline.mjs`, help keys, styles and script references | `tests/test_dashboard_markup.py::test_the_retired_dialog_editor_markup_help_styles_and_script_are_removed` | `#pipeline-graph`, `#add-reviewer`, `#slot-editor`, "Reviewer pipeline", module, help keys, selectors and `pipelineEditor`/`placeSlot` absent |
| `#base-credentials` stays without the staged sentence | `::test_base_credentials_stays_in_the_dialog_without_the_editor_sentence` | id present; old sentence absent |
| Summary/link present for empty, v1 and v2; no editor | `tests/browser/repositories.spec.cjs` "the dialog keeps the summary and link and shows no editor for a empty/v1/v2 pipeline" | summary sentence, link href, no editor elements or heading |
| Dialog save sends neither pipeline key; stored pipeline unchanged | `repositories.spec.cjs` "a dialog save omits both pipeline keys and keeps the stored empty/v1/v2 pipeline" | payload lacks `review_pipeline`/`review_key_updates`; stored pipeline equal |
| Help tip on the Edit in mergeCraft link | `tests/browser/context-help.spec.cjs` "merge methods, merge confirmation and destructive confirmations explain their actions without applying them" (the link tip replaces the old slot-editor block) | tooltip names the mergeCraft tab; no write |
| `review_key_updates` accepted with deprecation answer and warning | `tests/test_settings_and_sources.py::test_put_review_key_updates_is_accepted_with_a_deprecation_answer` | 200 `{"ok": true, "deprecated": ["review_key_updates"]}`; warning names repo and key names, never values; empty field gives plain `{"ok": true}` |

### D11 deliberately removed assertions

| Removed assertion | Replacement |
|-------------------|-------------|
| `tests/test_pipeline.mjs` whole file (`placeSlot` promote/move/compact; `isV1Expressible`) — deleted in W4.R | W1.4 capability table above + mergeCraft page-model tests |
| `tests/browser/context-help.spec.cjs:87–93` (`#add-reviewer` → `#slot-editor`, `#slot-key` tip) — deleted in W4.R | `context-help.spec.cjs` "merge methods, merge confirmation and destructive confirmations explain their actions without applying them": tooltip on `#repo-mergecraft-edit` in the same test |
| `tests/browser/repositories.spec.cjs:245` plan 0006 read-only-dialog case ("a pipeline the dialog cannot express…") — deleted in W4.R | `repositories.spec.cjs` "the dialog keeps the summary and link and shows no editor for a empty/v1/v2 pipeline" and dialog-save omission tests |
| `tests/test_editor_shell.mjs` plan 0006 `unknown-type` case for `preview`/`try` — replaced in W1.3 | W1.3 shell preview/try tests |

## W1 baseline (RED, base `d2b6f2d`)

Commands and evidence:

- `uv run pytest -q tests/test_editor_preview.py tests/test_editor_try.py tests/test_editor_contract.py tests/test_editor_dialog_replacement.py tests/test_dashboard_markup.py tests/test_settings_and_sources.py tests/test_editor_proxy.py`
  → **113 passed, 44 xfailed**; saved at `.ignorelocal/evidence/0007-try-preview/w1-python-red.txt`.
- `node --test tests/*.mjs` → **154 pass, 8 skipped** (the eight new node cases marked
  `green after W2`/`W3`); saved at `.ignorelocal/evidence/0007-try-preview/w1-node-red.txt`.
- `npm --prefix tests/browser test -- context-help.spec.cjs repositories.spec.cjs mergecraft.spec.cjs`
  → **78 passed, 18 skipped** (the new browser cases marked `green after W3`/`W4`; the new
  add/reorder/remove save case and the new-key shell case are baseline characterisations);
  saved at `.ignorelocal/evidence/0007-try-preview/w1-browser-red.txt`.
- `uv run ruff check` and `uv run ruff format --check` on the changed tests: clean;
  `uv run pyright -p pyproject.toml`: 0 errors.

GREEN markers by wave: W2 → preview decision/route, shell preview + compute plan/catalog,
proxy plan/catalog, preview recording; W3 → try route/shell/browser/recording; W4 → dialog
removal/deprecation markup/browser tests.

## Amendments

- W4.R: removed every `green after W4` marker from `tests/test_dashboard_markup.py` and
  `tests/test_settings_and_sources.py`, unmarked the W1.4/W1.5 browser cases (including the
  stub-frame try accept/cancel cases), deleted `tests/test_pipeline.mjs`, removed the old
  `#add-reviewer`/`#slot-editor`/`#slot-key` block from `context-help.spec.cjs` in favour of
  the `#repo-mergecraft-edit` tip in the same test, and deleted the plan 0006 read-only-dialog
  case from `repositories.spec.cjs`. Evidence `.ignorelocal/evidence/0007-try-preview/w4-r.txt`.
- W3.R: removed every `green after W3` marker from `tests/test_editor_try.py`,
  `tests/test_editor_contract.py::test_the_try_recording_equals_the_live_answer`, and the
  shell try tests. Unmarked result: `pytest tests/test_editor_try.py tests/test_editor_contract.py`
  34 passed; `node --test tests/test_editor_shell.mjs` 35 pass; evidence
  `.ignorelocal/evidence/0007-try-preview/w3-r.txt`. Browser try tests stay marked until
  W4.R because they belong to W1.4.
- W2.R: removed every `green after W2` marker from `tests/test_editor_preview.py`,
  `tests/test_editor_proxy.py::test_plan_and_catalog_reach_their_recorded_upstream_paths`,
  `tests/test_editor_contract.py::test_the_preview_recording_equals_the_live_answer`, and the
  shell preview/compute tests. Unmarked result: 75 passed, 1 xfailed (the W3 try recording),
  node 30 pass, 5 skipped (W3 try shell tests); evidence
  `.ignorelocal/evidence/0007-try-preview/w2-r.txt`.
- W1: the plan's W1.2 phrase "bot hold recorded on the new run" is tested as the existing
  `retry_pull_request_run` contract: a held bot revision's retry is an operator approval and
  queues the new run exactly like `POST /api/runs/{rid}/retry`; the old held row keeps
  `BOT_HOLD`. No new hold is invented on the new row.
