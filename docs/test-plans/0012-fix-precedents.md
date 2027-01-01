# Test plan — precedents for the lane fix agent

The contract-to-test map of the optional [precedent file](../lanes.md#what-an-attempt-does)
a lane fix attempt gets, and of the evaluation that says whether the search finds the right
[failure record](0010-failure-records.md). A stub engine stands in for the container. Every
text is synthetic. None starts Docker, calls a model or contacts github.com. Run the
[project checks](../../README.md#development) for the current result.

| Path | What |
|------|------|
| `tests/test_lane_precedents.py` | the setting, who can be a precedent, bounds, redaction, trust, failure |
| `tests/test_failure_eval.py` | the committed set, the measures, the replay |
| `tests/fixtures/failure-memory/eval-set.jsonl` | the synthetic failures the search is measured on |
| `tests/fixtures/failure-memory/held-out-*.jsonl` | other synthetic failures, to check a rule that was chosen on the first set |
| `tests/failure_growth.py` | generated unrelated failures that make a store large |
| `tests/test_lane_editor.mjs`, `tests/test_lanes.mjs`, `tests/browser/lanes.spec.cjs` | the setting in the rules editor, the count on an attempt |

## The file

| Contract | Test in `test_lane_precedents.py` |
|----------|------|
| Only `off`, `shadow` and `on`; the default is `off` | `test_lane_config_accepts_only_off_shadow_on` |
| `off` reads no record and leaves the task and evidence as they were | `test_off_leaves_control_byte_identical`, `test_off_reads_no_record` |
| `shadow` keeps the record ids and what the rule compared, without text, and writes no file | `test_shadow_writes_ids_to_result_json_and_no_file`, `test_shadow_keeps_what_the_rule_decided_on_and_no_text` |
| `on` writes one file inside the untrusted envelope | `test_on_writes_precedents_json_with_envelope`, `test_no_candidate_gives_empty_list` |
| A precedent is a resolved failure of another same-repository pull request that a commit fixed | `test_only_resolved_same_repository_same_repo_records_qualify`, `test_a_fix_of_the_staging_branch_leaves_out_the_pull_requests_it_is_for` |
| A commit that failed again fixed nothing | `test_a_commit_that_failed_again_is_not_a_fix`, `test_a_fix_whose_commit_only_needed_a_rerun_still_counts` |
| Records that cannot be one take no place | `test_records_that_cannot_qualify_do_not_use_up_the_places` |
| The decision is the same in a small and a large store | `test_unrelated_records_do_not_change_the_decision` |
| A store without a like failure gives none, however large or small | `test_a_large_store_without_a_like_failure_gives_none`, `test_the_only_record_of_a_store_is_no_precedent_*`, `test_the_line_that_closes_every_failed_step_*` |
| The first record of a store can be one, and a failure that keeps coming back is still found | `test_the_first_record_of_a_store_can_be_a_precedent`, `test_a_failure_that_keeps_coming_back_is_still_found` |
| Half of the words is enough; equal matches come newest first; without the index only signatures match | `test_half_of_the_words_*`, `test_records_that_match_equally_*`, `test_without_the_index_*` |
| Weak evidence attaches nothing | `test_signature_match_qualifies_and_weak_text_match_does_not`, `test_a_failure_without_output_has_no_precedent` |
| At most 3 precedents, 1,200 bytes of an excerpt, 600 of a summary and 6,000 in all | `test_budget`, `test_at_most_three_short_precedents` |
| Text is redacted again with the credentials stored now | `test_credential_in_a_record_is_absent_from_the_file` |

## What stays as it was

| Contract | Test in `test_lane_precedents.py` |
|----------|------|
| The instruction is one constant, with or without the file | `test_prompt_is_identical_with_and_without_precedents` |
| The task, the evidence, the environment and the limits do not change | `test_task_json_and_evidence_json_unchanged`, `test_engine_env_and_limits_unchanged` |
| The guard gives the same verdict beside a precedent that asks for a refused change | `test_guard_verdict_is_the_same_with_a_hostile_precedent`, `test_guard_functions_take_no_precedent` |
| No text of a precedent reaches GitHub, a lane reason, `result.json` or the log | `test_precedent_text_reaches_no_commit_message_pr_body_or_lane_reason` |
| An error or a slow search starts the attempt without the file | `test_retrieval_error_*`, `test_retrieval_timeout_*`, `test_an_attempt_that_left_no_record_gets_no_file` |
| With failure records turned off, records left from before are not used | `test_records_left_from_before_the_memory_was_off_are_no_precedents` |

## The evaluation

| Contract | Test in `test_failure_eval.py` |
|----------|------|
| The set has 40 answerable queries in 12 families, 60 other records and 10 queries without an answer; half of the families moved to another job | `test_set_meets_its_size_rules`, `test_half_of_the_families_moved_to_another_job`, `test_near_misses_share_the_step_of_a_family` |
| The false precedent rate does not grow when 2,000 unrelated failures of either kind are added, on any set | `test_the_false_precedent_rate_does_not_grow_with_the_store` |
| The held-out sets share no failure with the first one | `test_held_out_sets_share_no_failure_with_the_committed_one` |
| The measures equal values worked out by hand | `test_metrics_on_a_hand_computed_ranking`, `test_queries_without_relevant_records_*`, `test_vocabulary_miss_count` |
| A query sees only failures that were recorded and fixed before it | `test_search_sees_only_records_older_than_the_query` |
| The report is one JSON object | `test_report_is_one_json_object_with_all_fields` |
| The replay reads the database read-only, writes one private sheet and never replaces one | `test_replay_sheet_and_score_round_trip`, `test_harness_opens_no_write_connection`, `test_a_labelled_sheet_is_never_overwritten` |
| No field of the sheet holds a credential added after capture, not even in the lower-cased form of the stored error lines | `test_a_credential_added_after_capture_is_in_no_field_of_the_sheet` |
| A label the search did not find is compared with the stored query | `test_a_label_the_search_did_not_find_*`, `test_a_query_that_is_no_longer_stored_is_an_error` |
| A sheet of a version that had no word share is refused | `test_a_sheet_of_an_earlier_version_is_an_error` |
| A label must name a record; a repository whose credentials cannot be read is left out | `test_a_label_that_is_no_record_is_an_error`, `test_a_repository_with_unreadable_credentials_is_left_out` |

The sets are fixed. A change to the search is measured on them; a set is not changed to make a
measure pass. The rule for text matches was chosen on the first set and on held-out sets 1 and
2. Set 3 was written before the final rule and only opened after it, so it alone says what to
expect of other failures. It no longer does for a rule that is chosen by looking at it.
