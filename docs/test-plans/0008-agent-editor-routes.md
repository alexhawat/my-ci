# Test plan — plan 0008 agent editor routes

Contracts: spec §8 (agent editor API and MCP), plan decisions D1–D11. All tests drive the
real FastAPI app; GitHub is faked by `tests/editor_support.py` and no Docker process starts.
The synthetic installation is `tests/editor_support.py` (`o/r`, `o/watch`, `o/off`,
`o/other`, `synthetic-review-key`, commit `c`*40).

## Contract → test map

| Contract | Test | Invocation path | Observable |
|---|---|---|---|
| D2 four read routes equal the dashboard's answers | `tests/test_agent_editor.py::test_the_agent_index_is_the_dashboards`, `..._repository_list_...`, `..._load_...`, `..._effective_...` | HTTP through the real app, agent routes with a bearer token | same JSON as the `/api/editor/v1` route; contract number; load record fields |
| D2/D4 read scope | `...::test_every_read_route_needs_read` | HTTP, write-config / write-runs tokens | `403 {"detail": "Scope 'read' required"}` and one audit row per call |
| D3 mergeCraft gate | `...::test_the_mergecraft_add_on_gates_every_editor_route` | HTTP, all scopes, add-on off | `404 {"detail": "Not Found"}` on all five |
| D3 Agent access gate | `...::test_the_agent_access_add_on_gates_every_editor_route`, `...::test_a_malformed_body_does_not_reveal_an_absent_editor_route`, `...::test_agent_access_off_wins_when_both_addons_are_off` | HTTP, all scopes, add-on off; malformed body and wrong method; both add-ons off | `404` with the unknown-path body, even before body parsing; Agent access wins when both are off |
| D3 one gate for both surfaces | `...::test_the_shared_gate_hides_the_dashboard_editor_too`, `...::test_the_dashboard_gate_keeps_the_access_answers_when_signed_out`, `...::test_mergecraft_off_leaves_the_other_agent_routes_alone`, `...::test_an_absent_editor_surface_writes_no_audit` | dashboard `/api/editor/v1` and agent `/api/agent/v1`, mergeCraft off | dashboard malformed body/wrong method also 404; signed-out answers and security headers equal an unknown path; non-editor agent routes still answer; no audit row from an absent surface |
| D2 order matches the dashboard | `...::test_an_unknown_repository_is_404_before_the_body_is_parsed` | HTTP unknown repo + an invalid body | `404 unknown-repo`, not 422 |
| D2 unknown repository | `...::test_an_unknown_repository_is_404_unknown_repo` | HTTP load / effective / save | `404 {"detail": "Unknown repository", "code": "unknown-repo"}` |
| D9 not-loaded before effective | `...::test_effective_before_a_load_is_409_not_loaded` | HTTP effective without a load | `409 not-loaded` |
| D8/D9 effective writes nothing and reports a missing credential | `...::test_effective_after_a_load_writes_nothing_and_names_a_missing_credential` | HTTP load then effective | `missing-credential` blocker; secrets/runs/audits/config/load record unchanged; no GitHub call |
| D9 1 MiB request cap | `...::test_an_effective_body_over_one_mib_is_refused`, `...::test_a_review_body_over_one_mib_is_refused` | HTTP body > 1 MiB | `413 too-large`, nothing stored |
| D6 one agent audit row per call | `...::test_each_read_call_writes_one_agent_audit_row` | HTTP four read calls | exact `(action, path, detail)` rows |
| D5/D6 save done-when | `...::test_the_save_done_when_stores_the_review_keys_answers_a_revision_and_audits` | HTTP PUT with write-config | new revision; only review keys changed; `editor_audit` actor `agent:<id>`, action `save-review`, result `ok`; agent audit `write`/`review pipeline` |
| D5 stale revision | `...::test_a_stale_agent_save_is_409_and_audited` | HTTP PUT twice with the first revision | `409 stale` + current revision; `refused:stale` row |
| D5 read-only mode | `...::test_a_repository_that_is_not_run_is_read_only` (watch, off) | HTTP PUT | `409 read-only`; `refused:read-only` row |
| D5 validation refusal | `...::test_a_validation_refusal_is_422_invalid_and_audited_without_a_label` | HTTP PUT on a row `RepoConfig` refuses | `422 invalid`; `refused:invalid`; `changed` holds key/reviewer names, never the slot label |
| D5 pipeline refused by the contract | `...::test_a_pipeline_the_contract_refuses_stores_nothing` | HTTP PUT with duplicate chain slots | `422 invalid`, nothing stored |
| D5 persist refusal passes through | `...::test_a_persist_refusal_passes_through_with_its_status_and_text` | HTTP PUT, missing credential value | `400 refused` with `Enter a private value for …` |
| D5 extra keys refused | `...::test_extra_body_keys_are_refused_and_store_nothing` | HTTP PUT with `review_key_updates`/`enabled`/`workflows`/`auto_merge` | `422 invalid`, byte-identical store |
| D5 non-review keys untouched | `...::test_keys_outside_the_review_set_are_byte_equal_after_a_save` | HTTP PUT on a materialized row | `enabled`, `workflows`, `lanes`, `auto_merge` JSON-equal |
| D6 scope denial writes only the agent audit | `...::test_a_scope_denial_writes_only_the_agent_audit` | HTTP PUT with read / write-runs | `403`, no `editor_audit`, one agent audit row |
| D7 forbidden routes per scope set | `tests/test_agent_editor_forbidden.py::test_a_forbidden_route_is_absent_and_changes_nothing` (13 routes x 4 scope sets) | HTTP | `404/405`; secrets, runs, editor audit, agent audit, config, GitHub counters unchanged |
| D7 bearer on dashboard routes | `...::test_a_bearer_token_changes_nothing_on_dashboard_routes` | HTTP with and without bearer | identical status and body |
| D8 planted secrets | `...::test_no_stored_secret_value_reaches_an_answer_or_an_audit` | HTTP five routes | no review/CI/App value, no ciphertext, in answers or either audit table |
| D10 MCP tool list | `tests/test_agent_access.py::test_mcp_lists_the_two_review_pipeline_tools_and_no_forbidden_name` | MCP over `/agent/mcp` | both tools, exact input properties, no forbidden word in a tool name |
| D10 MCP get | `...::test_mcp_get_review_pipeline_is_the_http_answer` | MCP call | JSON equal to the HTTP load answer |
| D10 MCP set | `...::test_mcp_set_review_pipeline_needs_write_config_and_saves` | MCP call with read then write-config | error for read; save + `editor_audit` actor `agent:<id>` |
| D3 MCP gate | `...::test_mcp_review_pipeline_tools_are_absent_with_mergecraft_off` | MCP get and set with mergeCraft off | `Not Found` tool error, no `editor_audit`, store unchanged |
| D4 no new scope | `...::test_editor_routes_add_no_new_scope` | direct import | `VALID_SCOPES` unchanged |
| D11 recorded answers | `tests/test_editor_contract.py::test_the_agent_recordings_equal_the_live_answers`, `..._success_answer_is_the_dashboards`, `..._has_the_required_cases` | live agent app vs `tests/fixtures/editor-contract/agent/` | exact equality; success body equals `my-ci/<route>.json`; required scenario set |

## Markers

No `green after Wn` markers: the W1 suite is authored unmarked and is expected to fail until
W2/W3 add the routes and tools. W2.R and W3.R run the same tests unmarked.
