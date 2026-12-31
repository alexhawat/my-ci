# Test plan — failure search

The contract-to-test map of the search over the [failure records](0010-failure-records.md):
who can ask "seen before, and what fixed it", and what the answer may hold. The tests use a
temporary data directory and synthetic text. None starts Docker or contacts github.com. Run
the [project checks](../../README.md#development) for the current result.

| Path | What |
|------|------|
| `tests/test_failure_search.py` | ranking, filters, hostile text, bounds, redaction, failure |
| `tests/test_failure_api.py` | the dashboard routes, the delete, the agent route and the MCP tool |
| `tests/test_failure_memory.mjs` | the "Seen before" markup |
| `tests/browser/failure-memory.spec.cjs` | the panel in the run and lane attempt views, desktop and phone |

## Search

| Contract | Test in `test_failure_search.py` |
|----------|------|
| The same signature ranks before any text match; resolved first, then newest | `test_same_signature_ranks_before_any_text_match`, `test_resolved_before_unresolved_then_newest` |
| Times, ids, numbers and temporary paths do not change the first result | `test_volatile_parts_do_not_change_the_first_result` |
| Each filter narrows the answer, alone and together | `test_filters_repo_workflow_signature_outcome`, `test_unresolved_filter` |
| A search by run or attempt leaves out its own head and stays in its repository | `test_reference_head_is_excluded`, `test_a_reference_stays_in_its_repository` |
| A run or attempt finds its record after a retry took the record over; an unknown one is an error | `test_an_earlier_attempt_*`, `test_an_attempt_refers_*`, `test_unknown_run_and_attempt_are_not_an_empty_answer` |
| Query syntax in the caller's text has no effect | `test_match_syntax_in_text_is_inert`, `test_match_query_quotes_at_most_32_distinct_tokens` |
| Text with no searchable word finds nothing; no text lists by filter | `test_text_without_a_searchable_word_*`, `test_empty_text_uses_signature_and_filters_only` |
| At most 10 results, 1,500 characters of an excerpt and 16,000 bytes | `test_limit_is_clamped_to_1_and_10`, `test_excerpt_cut_to_1500_characters`, `test_answer_fits_16000_bytes_by_dropping_from_the_end`, `test_a_lane_record_with_many_checks_still_fits` |
| Text is redacted again with the credentials stored now, before it is cut | `test_credential_added_after_capture_is_redacted_on_read`, `test_a_secret_is_redacted_before_the_excerpt_is_cut` |
| Unreadable credentials leave out that repository | `test_unreadable_credentials_omit_that_repository_with_reason` |
| Without the index, or with a database error, the answer says so | `test_index_unavailable_*`, `test_database_error_returns_empty_with_reason` |
| Search never opens a write connection | `test_search_opens_no_write_connection` |

## Routes, delete and agents

| Contract | Test in `test_failure_api.py` |
|----------|------|
| A run and a lane attempt answer; an unknown id is 404 | `test_run_similar_failures_route`, `test_attempt_similar_failures_route`, `test_unknown_run_or_attempt_is_404` |
| A search that fails leaves the run readable | `test_a_search_that_fails_leaves_the_run_readable` |
| A delete is a stored request that the worker applies once, also with the memory off | `test_delete_stores_a_request_and_worker_applies_it`, `test_delete_is_applied_with_the_memory_off` |
| A delete needs the dashboard's identity and origin | `test_delete_is_refused_without_the_dashboard_write_guard` |
| No agent route or tool deletes | `test_no_agent_route_or_tool_deletes_records` |
| The agent route and tool need `read`, give the same answer and are audited | `test_route_and_tool_*`, `test_call_is_audited_as_read` |
| The notice and the tool description are fixed, whatever a record says | `test_tool_is_listed_with_fixed_description`, `test_envelope_*`, `test_hostile_excerpt_stays_inside_results` |

## Panel

The node tests render records whose every field holds markup and check that it stays text, that
a commit is linked only for a 40-hex id and a run only while it is retained. The browser tests
open the panel in both views, check that no script of a record runs, and cover the delete button.
