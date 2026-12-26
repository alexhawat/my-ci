# Test plan — base-config pull request (plan 0002)

Historical results below describe the original build. For the current contract, see
[tests/test_editor_base_pull.py](../../tests/test_editor_base_pull.py) and run the [project checks](../../README.md#development).

Source: plan 0002 W1, editor specification §3.2 and §11. Every GitHub call ends at a
fake; no test reads `LOCALCI_TOKEN_FILE`, starts Docker or contacts github.com.

## Contracts and where they are covered

| Contract | Test(s) | Invocation path | Observable |
|----------|---------|-----------------|------------|
| Dry run reads the tip and the current file and answers my-ci's own diff (D9, W1.1) | `tests/test_editor_base_pull.py::test_a_dry_run_reads_the_tip_and_the_file_and_answers_my_ci_s_diff`; `test_a_missing_file_at_the_tip_is_created`; `test_a_file_without_a_final_newline_diffs_as_difflib_does`; `test_a_non_utf8_current_file_is_diffed_from_empty_with_a_note` | `POST /api/editor/v1/repos/o/r/base-pull` with `dryRun: true` through the real dashboard app | `{"diff", "branch"}`, the diff equals `difflib.unified_diff`; only the two GETs are recorded; no audit row |
| A real request writes one file on one new branch and opens one pull request in the done-when order (D5–D8, W1.1) | `test_a_real_request_writes_one_file_in_the_done_when_order`; `test_no_write_uses_patch_delete_merge_force_or_the_default_branch` | same route with `dryRun: false` | exact `(method, path)` list; blob/tree/commit/ref/pull bodies; `{"url", "number"}`; one `editor_audit` row `open-base-pull`/`ok` |
| A moved tip is `409 stale` and names the tip (D5, W1.2) | `test_a_moved_tip_is_stale_with_the_tip_in_the_answer` (dry and real) | route | status `409`, `code` `stale`, `branch`/`commit` of the tip, only the tip read |
| `too-large` at 512 KiB + 1 and accepted at exactly 512 KiB (D4, W1.2) | `test_a_text_over_512_kib_is_refused_before_any_network`; `test_exactly_512_kib_is_accepted` | route, dry and real | `422 too-large` before any GitHub call; exactly the cap accepted |
| `not-utf8` and `not-a-mapping` refusals (D4, W1.2) | `test_a_text_that_does_not_encode_is_not_utf8`; `test_a_text_that_is_not_a_yaml_mapping_is_refused` (invalid YAML, list, scalar, empty) | route, dry and real | `422` with the code; zero GitHub requests |
| `no-change` compares the bytes at the tip (D4, W1.2) | `test_the_current_text_is_no_change` | route, dry and real | `422 no-change` after the two reads; no write |
| `read-only`, `unknown-repo`, add-on off (D2, W1.2) | `test_only_a_repository_in_run_mode_may_open_a_pull_request`; `test_an_unknown_repository_is_404_unknown_repo`; `test_with_the_add_on_off_the_route_is_absent` | route on `o/watch`, `o/off`, `o/missing`, add-on off | `409 read-only`, `404 unknown-repo`, `404` same body as an unknown path; zero GitHub calls |
| Branch reuse on a 422, other refusals pass through (D7, W1.3) | `test_an_existing_branch_at_the_same_commit_is_reused`; `test_an_existing_branch_at_another_commit_passes_githubs_422` | route with `FixGitHub.ref_conflict` | reuse keeps one commit and continues; another commit returns GitHub's 422 |
| An open pull request for the head is returned and none is opened (D8, W1.3) | `test_an_open_pull_request_for_the_head_is_returned_and_none_is_opened` | route | `{"url", "number"}`, no `POST pulls`, query `head=<owner>:<branch>` |
| GitHub's status at each of the five writes; connection failure; branch left in place (D11, W1.3) | `test_each_of_the_five_writes_reports_githubs_status` (5 paths × 403/404/422); `test_a_connection_failure_is_502_github_unavailable`; `test_a_failure_after_the_branch_exists_keeps_it_and_says_so` | route with a recorded failure in the fake | same status with `code` `github-refused`; `502 github-unavailable`; branch name in the message and still in the fake |
| Summary escaping and the fenced diff (D9, W1.4) | `test_summary_lines_cannot_create_markup_mentions_links_or_a_second_item`; `test_the_published_fence_holds_the_dry_run_diff`; `test_the_fence_is_longer_than_any_backtick_run_in_the_diff`; `test_a_long_diff_is_cut_with_a_note_and_the_body_stays_under_the_limit` | `localci.editor_base_pull.pull_body` directly and the published `POST pulls` body | no tag/mention/issue link/second list item; fence 4/6 for 3/5 backticks; cut note; body < 65,536 with 50 full lines |
| Body shape and unknown keys (D3, W1.4) | `test_a_body_outside_the_shape_is_422_invalid` (51 lines, 201-character line, `diff` key); `test_a_missing_dry_run_is_422_invalid`; `test_fifty_lines_of_two_hundred_characters_are_accepted` | route | `422 invalid`, no GitHub call, no audit row; the bounds accepted |
| Rate limit: one real request per repository per 30 s; dry runs neither start nor are refused (D10, W1.5) | `tests/test_editor_api.py::test_a_second_real_base_pull_within_30_seconds_is_429`; `test_a_dry_run_neither_starts_nor_is_refused_by_the_window`; `test_a_shape_or_content_refusal_does_not_start_the_window`; `test_a_stale_real_request_starts_the_window`; `test_a_no_change_real_request_does_not_start_the_window` | route with an injected `localci.editor_api.monotonic` clock | `429 rate-limited` with `Retry-After`; the first after 30 s passes; a dry run or a shape/content refusal never consumes the window, a stale request does, and a no-change request refunds it |
| One audit row per real request, never the text, diff or summary (D11, W1.5) | `test_a_real_base_pull_writes_one_audit_row_and_never_the_text`; `test_a_real_read_only_base_pull_is_audited_and_a_dry_run_is_not` | route, then `store.editor_audit` | `ok` / `refused:<code>`, `changed` `[".mergecraft/config.yaml"]`; the text, diff and summary absent; dry run writes no row |
| Only a dashboard session; not the agent API; wrong origin (D12, W1.5) | `test_a_bearer_agent_token_cannot_call_base_pull`; `test_a_base_pull_with_the_wrong_origin_never_reaches_github`; `test_the_base_pull_route_is_not_on_the_agent_api` | auth-enabled app without a session; wrong `Origin`; `/api/agent/v1/repos/o/r/base-pull` | `401`, `403`, `404`; no GitHub request |
| `open_pull_for_head` query and error (D8, W1.6) | `tests/test_github_base_pull.py` (3 tests) | `GitHub.open_pull_for_head` through `httpx.MockTransport` | `GET repos/o/r/pulls?state=open&head=o:<branch>`; first item / `None`; `GitHubError` unchanged |
| The recorded answers equal the live answers (W1.6) | `tests/test_editor_contract.py::test_the_recorded_answers_equal_the_live_answers`; `test_every_route_of_this_plan_has_a_recorded_answer` | the synthetic installation of `tests/editor_support.py` through `base_pull_harness` | `my-ci/base-pull.json` and `my-ci/base-pull-dry-run.json` byte-equal the live JSON |

## RED baseline (W1, 5efdde2)

Command:

```bash
uv run pytest -q tests/test_editor_base_pull.py tests/test_github_base_pull.py tests/test_editor_api.py tests/test_editor_contract.py
```

Observed: **66 failed, 48 passed**.
The failures are the contracts above: no `POST …/base-pull` route (404/405), no
`GitHub.open_pull_for_head` and no `localci.editor_base_pull`, so the dry run, writes,
refusals, rate limit, audit and recorded answers all fail. The suite collects with no
import errors because the new module is imported inside the tests that need it.

Passing on the baseline (characterisations, not green claims):

- Plan 0001's `tests/test_editor_api.py` tests and
  `tests/test_editor_contract.py::test_the_recorded_answers_equal_the_live_answers`'s
  sibling checks for the six existing routes.
- The guards that end at the middleware before a route exists: add-on off `404`, wrong
  origin `403`, bearer agent token `401`, and the agent API `404`. They must keep
  passing after the route exists; the other tests prove the route is reached when the
  guards pass.
- `tests/test_review_policy.py`, `tests/test_review_permissions.py` and
  `patches/test_*.py` are untouched contracts and keep their baseline result.

## Wn.R reconciliation

W2.R runs W1.1–W1.4 and W1.6; W3.R runs W1.5 and the full command list. No
`green after Wn` marker is used: W1 is one RED suite for the whole plan, and every
test is already an ordinary test.

Amendments during reconciliation:

- W3.R: the `not-utf8` case sends an escaped JSON body because httpx encodes JSON with
  `ensure_ascii=False` and cannot carry a raw lone surrogate; the contract is unchanged.
- W3.R: the no-forbidden-write guard checks `path.endswith("/merges")` instead of the
  substring `merge`, because the write path `.mergecraft/config.yaml` contains it.

## WV review-fix coverage (2026-12-09)

- F1 (window reservation): `test_two_concurrent_real_requests_are_limited_to_one`,
  `test_a_stale_real_request_starts_the_window`,
  `test_a_no_change_real_request_does_not_start_the_window`.
- F2 (deep YAML): the `"[" * 500 + "]" * 500` case in
  `test_a_text_that_is_not_a_yaml_mapping_is_refused`.
- F3 (summary encoding): `test_a_summary_line_that_is_not_utf8_is_422_invalid`.
- F4 (fence and body budget): `test_a_very_long_backtick_run_keeps_the_body_under_the_limit`,
  `test_the_body_budget_cut_does_not_claim_a_60_000_character_diff`.
- F5 (strict `dryRun`): `test_dry_run_must_be_a_boolean`.
