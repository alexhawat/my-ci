# Test plan — pipeline v2 and native slot credentials (plan 0006)

Historical results below describe the original build. For the current contract, see
[patches/test_review_pipeline_image.py](../../patches/test_review_pipeline_image.py) and run the [project checks](../../README.md#development).

One reader (`localci/review_pipeline.py:pipeline_v2`) carries the stored pipeline, and
one function (`localci/review_config.py:effective_review_config`) decides what a run
writes. The tests below pin those contracts; the live image gates (build, `credentialEnv`
visibility) are recorded as not run in this execution.

| Contract | Test file | Invocation path | Observable |
|----------|-----------|-----------------|------------|
| Shape 1 read as shape 2 (D2) | `tests/test_review_pipeline_v2.py::test_shape_1_is_read_as_sequential_shape_2_reviewers` (1, 2, 16 chains) | Direct call | Names, `after`, lens, required, timeout, chain. |
| Roster bounds (D4) | `tests/test_review_pipeline_v2.py` (name 33, `after` list/later/unknown, timeout 59/901, 17 reviewers, duplicate names, lens 81, duplicate positions) | Direct call | Error type and message. |
| Mixed shapes refused (D1) | `tests/test_review_pipeline_v2.py::test_a_mixed_shape_is_refused` | Direct call | `ValueError`. |
| Shape 2 stored unchanged (D3) | `tests/test_review_pipeline_v2.py::test_a_v2_pipeline_is_stored_unchanged_through_the_editor_api` | HTTP `PUT …/review` | Stored `review_pipeline` equals the body. |
| `credentialEnv`, parallel reviewers, lens/timeout, `rosterRequired` (D5) | `tests/test_effective_review.py` (`test_parallel_reviewers…`, `test_lens_and_timeout…`, `test_one_not_required…`, `test_an_all_required…`, `test_credential_env…`) | Direct call | Binding keys, `review.rosterRequired`, origins. |
| Runner bytes: no control file, `credentialEnv` (D2/D7) | `tests/test_review_golden.py` (14 cases, `one-reviewer-v2`), `tests/test_review_permissions.py::test_the_run_writes_no_control_file…` | Real `Runner.execute` with fake Docker | Recorded `review-config.yaml`, `review-env`; no `local-review-pipeline`. |
| Bootstrap starts `mergecraft` (D7) | `tests/test_review_permissions.py::test_the_bootstrap_no_longer_checks_for_a_patched_module` | Source assertion | No deleted-module check. |
| Delete a key used by a shape 2 reviewer (D1) | `tests/test_settings_and_sources.py::test_deleting_a_key_used_by_a_shape_2_reviewer_is_refused` | HTTP `DELETE …/secrets/review/<name>` | `409`. |
| `fix_model` reads shape 2 (D1) | `tests/test_lane_fix_model.py` | Direct call | Chosen model. |
| Contract 2 (D11) | `tests/test_editor_contract.py`, `tests/test_editor_api.py` | HTTP + fixtures | `GET /` says 2; recorded answers equal live. |
| Load answers shape 2 (D3) | `tests/test_editor_api.py`, `tests/test_editor_model.py` | HTTP `GET …/repos/o/r` | `pipeline` is the shape 2 form. |
| Dialog expresses only shape 1 (D12) | `tests/test_pipeline.mjs` (`isV1Expressible`, payload omission), `tests/test_editor_list.mjs`, `tests/browser/repositories.spec.cjs` | Node + browser | Hidden controls, omitted save keys. |
| Preview/try unknown until 0007 (D11) | `tests/test_editor_shell.mjs` | Node | `unknown-type`. |
| Image pin and patch removal (D7/W4.1) | `tests/test_review_image_pin.py` | File reads + `git diff` | Deleted files absent, two tests still run, live-budget test unchanged. |
| Image rewrite (D8) | `patches/test_review_pipeline_image.py` | In-image script | Native bound roster, per-position keys, retry, hard error, one charge per attempt. |

Characterisations that stayed unedited: `tests/test_review_policy.py`,
`tests/test_review_permissions.py` (existing tests), `tests/test_review_evidence.py`,
`tests/test_review_startup.py`, `tests/test_compaction_journal.py`,
`tests/test_review_loop_guard.py`; in the image `patches/test_opencode_fallback.py`,
`patches/test_live_budget.py`, `patches/test_compaction_usage.py`,
`patches/test_review_loop.py`.

The image gates ran: the baseline image was built (23 PASS), the pre-0005 image refused
`credentialEnv` with exit 30, the pinned image proved the private-name rule, and the
`c10cf8d9` image built with all 14 tests (23 PASS) and label 2. The browser gate
(`npm --prefix tests/browser test`) was not run: its `node_modules` were absent and
installing them was outside this run's approvals; D12 is covered at the Node level and
by the committed browser spec.
