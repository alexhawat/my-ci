# Test plan — failure records

The contract-to-test map of the failure memory: what is kept of a failure after its run is
pruned, and what later fixed it. The tests use a temporary data directory and synthetic
text. None starts Docker, contacts github.com or a provider, or reads `LOCALCI_TOKEN_FILE`.
Run the [project checks](../../README.md#development) for the current result.

| Path | What |
|------|------|
| `tests/failure_support.py` | builders of runs, act output, lane attempts and review files |
| `tests/test_failure_store.py` | schema 17, the search index, retention, the setting |
| `tests/test_failure_records.py` | signature, capture before the prune, lane excerpts |
| `tests/test_failure_resolution.py` | what turned a failure green |
| `tests/test_review_summary.py` | the review summary |

## Storage and retention

| Contract | Test in `test_failure_store.py` |
|----------|------|
| A new database has the three tables, the index and its triggers | `test_fresh_database_is_schema_17_with_tables` |
| A populated schema 16 database upgrades with its rows and a mode 0600 `.pre-v17.sqlite` copy | `test_upgrade_from_16_keeps_rows_and_writes_pre_v17_copy` |
| The index follows inserts, updates and deletes | `test_fts_table_follows_inserts_updates_deletes` |
| Without FTS5 the upgrade succeeds and says the index is unavailable | `test_without_fts5_migration_succeeds_and_marks_index_unavailable` |
| A newer database is refused | `test_newer_database_is_still_refused` (passes before and after) |
| Records and summaries go by age, by default after 365 days; `0` removes everything | `test_prune_removes_records_older_than_setting`, `test_retention_defaults_to_365_days`, `test_setting_zero_removes_all` |
| A capture marker outlives its source | `test_markers_go_a_day_after_the_run_cutoff_once_their_source_is_gone` |
| The row limit removes the oldest unresolved records first and also bounds summaries | `test_row_limit_removes_oldest_unresolved_first`, `test_row_limit_applies_to_review_summaries` |
| The prune of runs and lane attempts is unchanged, even when the memory's own prune fails | `test_prune_of_runs_and_attempts_is_unchanged` (passes before and after), `test_a_failing_memory_prune_does_not_stop_the_history_prune` |
| Deleting a repository's records does not let a retained source bring them back | `test_purge_removes_one_repository_and_keeps_its_markers` |
| A backlog older than the cleanup age is read before it is deleted, in as many passes as it takes; what fixed a failure waits with it | `test_an_expired_backlog_is_recorded_before_it_is_pruned`, `test_a_sweep_out_of_time_leaves_the_rest_for_the_next_pass`, `test_what_fixed_a_waiting_failure_waits_with_it` |
| Reading that keeps failing holds the cleanup for a day only, and never with the memory off | `test_a_failed_sweep_holds_the_sources_for_a_day_only`, `test_with_the_memory_off_nothing_waits` |
| Turned off, the worker deletes every record when it starts | `test_a_worker_with_the_memory_off_deletes_the_records_when_it_starts` |
| An invalid `LOCALCI_FAILURE_MEMORY_DAYS` stops the worker before it opens the database | `test_invalid_retention_setting_stops_worker_start`, `test_valid_retention_settings` |
| The setting reaches the worker, the prune and `/api/state` | `test_compose_passes_the_setting_to_the_worker`, `test_the_workers_setting_reaches_the_prune_and_the_dashboard` |

## Capture

| Contract | Test in `test_failure_records.py` |
|----------|------|
| Each volatile part has a fixed placeholder | `test_normalize_line_replaces_each_volatile_part` |
| Error lines are anchors, at most 12 of 200 characters; otherwise the last five lines | `test_each_error_pattern_selects_an_anchor`, `test_anchor_lines_*` |
| The signature ignores volatile parts and separates steps and errors | `test_signature_*` |
| One record per failing step; one from the message when no step failed; none for other endings | `test_failed_run_leaves_one_record_per_failing_step`, `test_setup_error_leaves_one_record_from_the_message`, `test_cancelled_blocked_skipped_runs_leave_none` |
| Text is redacted before it is cut, stripped of control characters and bounded | `test_excerpt_is_redacted_before_it_is_cut`, `test_a_secret_in_a_step_name_or_the_message_is_redacted`, `test_control_characters_are_stripped`, `test_bounds` |
| A retry of the same head is one record | `test_retry_of_same_head_increments_occurrences` |
| A run is recorded before the prune removes it | `test_record_survives_controller_prune`, `test_monitor_captures_an_expiring_run_before_it_is_pruned` |
| An error is logged once without run text, and the prune still runs | `test_capture_error_marks_source_and_prune_still_runs`, `test_a_failing_sweep_does_not_stop_the_prune` |
| Unreadable credentials store nothing | `test_unreadable_credentials_store_nothing` |
| A source is recorded once, 50 per pass, oldest first | `test_sweep_is_idempotent_across_restart`, `test_a_pass_takes_the_fifty_oldest_sources` |
| A lane attempt leaves its class and checks; a fix adds the redacted job log and never the agent log | `test_lane_attempt_leaves_record_with_class_and_checks`, `test_fix_evidence_attaches_excerpt_and_never_the_agent_log` |
| A failing excerpt never stops a fix | `test_a_failing_excerpt_never_stops_the_fix` |

## Resolution and review summaries

`test_failure_resolution.py` has one test per way a failure is resolved: a re-run, a pushed
head, an agent fix, a lane re-run, a branch update. It also covers what resolves nothing: an earlier or
unrelated green run, a closed pull request, a red head that a fix made. The GitHub client of
these tests refuses every use.

`test_review_summary.py` covers the verdict, the counts and at most 100 fingerprints, that no
finding text is stored, and that a missing, oversized or invalid report stores nothing.
