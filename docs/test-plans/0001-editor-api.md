# Test plan — the editor API, one review-config function and the audit trail (plan 0001)

**Plan:** `.ignorelocal/waves/0001-editor-api-wave-plan.md` · **Spec:** §2, §3 (without
§3.2 and `try`), §4 · **Friend spec:** §3.1, §3.2 · **Owner:** `test-creator` · **Baseline:**
`d5a547e` (`SCHEMA_VERSION` 12).

This is the test-first suite for W1. Everything except `tests/test_review_golden.py` is red
on the baseline: `localci/review_config.py`, `localci/editor_model.py` and
`localci/editor_api.py` do not exist yet, and `localci/store.py` has no audit table. Cross-wave
reds carry a non-strict expected-failure marker naming the wave that greens them; W1.1 and the
three structural contract checks are characterisation and pass now.

All GitHub traffic is faked (`AsyncMock` on `controller.github`), no test contacts github.com,
starts Docker, reads `LOCALCI_TOKEN_FILE` or writes outside `tmp_path`. Every fixture value is
synthetic (`owner@example.com`, `o/r`, `a`*40, `synthetic-review-key`).

## Where things are

| Path | What |
|------|------|
| `tests/test_review_golden.py` | W1.1 characterisation of the bytes a review run writes |
| `tests/fixtures/review-config-golden/<case>/` | `review-config.yaml`, `local-review-pipeline`, `review-env`, `blocked.txt` |
| `tests/test_effective_review.py` | W1.2 `localci.review_config` |
| `tests/test_editor_model.py` | W1.3 `localci.editor_model` |
| `tests/test_editor_store.py` | W1.4 schema 13, `editor_audit`, `editor_load` |
| `tests/test_editor_api.py` | W1.5 the routes of spec §3 |
| `tests/test_editor_contract.py` | W1.6 the two halves of the contract |
| `tests/fixtures/editor-contract/` | `contract.json`, `my-ci/<route>.json`, `mergecraft/` |
| `tests/editor_support.py` | one synthetic installation shared by the API and contract tests |

## Contracts → tests

### §2 storage (`localci/store.py`, W3)

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| `SCHEMA_VERSION` is 13 (§2) | `test_editor_store.py::test_schema_version_is_thirteen` | direct call | the constant |
| Fresh database has `editor_audit` and `editor_audit_repo` | `::test_a_fresh_database_has_the_audit_table_its_index_and_rows` | `Store(path)` then `PRAGMA user_version`, `sqlite_master` | version 13, table and index present |
| A version-12 database opens at 13 with its rows and the table | `::test_a_version_twelve_database_migrates_and_keeps_its_rows` | build with the current code, `PRAGMA user_version=12`, reopen | version 13, table + index, `repos`/`runs` rows intact, `db.pre-v13.sqlite` written |
| `record_editor_audit(actor, repo, action, changed, result)` | `::test_record_editor_audit_round_trips` | direct call → `editor_audit` | all six spec columns, `changed` as a list |
| `editor_audit(repo)` reads one repository in insert order | `::test_editor_audit_reads_one_repository_in_insert_order` | direct call | two rows for `o/r`, none from `o/other` |
| Rows older than 180 days are deleted on insert (§2) | `::test_an_insert_prunes_rows_older_than_180_days` | raw `INSERT` of an old and a recent row, then one real insert | the 181-day row is gone, the 100-day row kept |
| `changed` holds key names and reviewer names only (§2) | `::test_a_stored_pipeline_never_puts_a_value_or_a_model_in_changed` | `changed_review_keys` → `record_editor_audit` → `editor_audit` | no secret value, no `model` string, no free-text label |
| `record_editor_load` / `editor_load` on `settings` | `::test_editor_load_round_trips_and_is_absent_before_a_load`, `::test_editor_load_is_replaced_not_appended` | direct call | the record for one repository, `None` before a load, one `editor_load:<repo>` row |
| `review_revision` = sha256 hex, first 16 (§2) | `test_editor_model.py::test_review_revision_is_sha256_hex_short`, `::test_review_revision_matches_a_recorded_vector` | direct call | shape and a fixed vector `a4ff1559f95837bf` for `{"review": true}` |

### §3 friend models and conversions (`localci/editor_model.py`, W3)

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| Round trip every field at both bounds | `test_editor_model.py::test_round_trip_reproduces_every_review_key` (15 cases), `::test_round_trip_keeps_a_null_ceiling` | `RepoConfig` → `settings_from_config`/`pipeline_from_config` → `review_keys` → `RepoConfig` | the eight review keys survive every bound |
| Camel-case keys of friend §3.2 | `::test_settings_use_the_friends_camel_case_keys`, `::test_settings_from_a_stored_config_take_repo_config_defaults` | `MyCiSettings.model_dump(by_alias=True)` | exactly the seven keys, `RepoConfig` defaults for a missing one |
| Bounds imported from `RepoConfig` | `::test_bounds_come_from_repo_config_not_a_copy` | field metadata vs the JSON schema | the same `le` |
| One case outside each bound (422-level) | `::test_settings_refuse_values_outside_repo_configs_bounds` (7 cases) | `MyCiSettings(**…)` | `ValidationError`, message fragment |
| Pipeline bounds of friend §3.2 | `::test_pipeline_refuses_chains_outside_the_contract` (4 cases), `::test_pipeline_model_is_a_bare_list`, `::test_pipeline_accepts_the_empty_pipeline_the_load_route_answers` | `MyCiPipeline.model_validate(list)` | `ValidationError` with the `review_pipeline` texts; a bare list dump; `[]` validates and dumps to `[]` |
| `review_revision` stability and sensitivity | `::test_review_revision_ignores_key_order`, `::test_each_of_the_eight_review_keys_changes_the_revision` (8), `::test_nothing_outside_the_review_keys_changes_the_revision` (8), `::test_a_missing_key_takes_its_repo_config_default` | `review_revision(dict)` | equal/unequal, defaults applied |
| `changed_review_keys` | `::test_changed_review_keys_names_keys_and_reviewers_only`, `::test_changed_review_keys_is_empty_for_an_unchanged_config`, `::test_changed_review_keys_never_holds_a_key_value`, `::test_changed_review_keys_names_a_plain_setting` | direct call | `["review_pipeline", "reviewer-2"]`, never a label or a model |

### §4 one function for the review config (`localci/review_config.py`, W2)

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| `FORCED` is the five documented settings | `test_effective_review.py::test_forced_is_the_five_documented_settings` | import | exact `(key, value)` rows with a reason |
| `config` carries the forced settings and the pipeline | `::test_config_carries_the_forced_settings_and_the_pipeline`, `::test_allow_fallback_is_true_only_when_a_chain_has_a_backup` | direct call | forced keys, `models`/`modelPin`/`allowFallback`/`modelFallbacks`, `agents.reviewer*`, base keys kept; `allowFallback` is `False` for two single-model chains and `True` once a chain has a backup |
| The offline prompt is not in `config` | `::test_the_offline_prompt_is_never_in_the_config` | direct call | `modeInstructions` untouched |
| One blocker per D4 code with today's sentence and `agent`/`slot` | `::test_each_blocker_code_carries_todays_sentence` (9 cases) | direct call | `(code, message, agent, slot)` tuples |
| Sections are only checked with a ceiling | `::test_a_section_is_only_checked_when_a_ceiling_is_set` | direct call | no blocker without a ceiling |
| Every blocker collected, in today's order | `::test_every_blocker_is_collected_in_the_order_todays_code_raises` | direct call | four blockers, provider before credential per slot |
| `secrets=None` needs no value | `::test_provider_env_and_routes_need_secret_values`, `::test_each_blocker_code_carries_todays_sentence[missing-credential-without-values]` | direct call | `provider_env`/`routes` are `None`; `missing-credential` blocker |
| `origins.agents` / `origins.keys` | `::test_origins_name_who_set_each_agent_and_key`, `::test_origins_hold_only_the_five_forced_keys_without_a_ceiling_or_pipeline` | direct call | exact maps, with and without ceiling/pipeline |
| Ceiling overrides the budget keys and keeps neighbours | `::test_ceiling_overrides_the_budget_keys_and_keeps_their_neighbours`, `::test_ceiling_fills_sections_the_base_left_out` | direct call | `runBounds`, `review.roundBudgets` |
| `fixed` carries the D5 entries | `::test_fixed_lists_every_value_my_ci_imposes_with_a_reason` | direct call | the eight entries with their exact reasons |
| `skip-paths` reported and absent from `config` | `::test_skip_globs_are_reported_and_removed_from_the_config`, `::test_no_skip_paths_entry_when_the_base_has_none` | direct call | `fixed` entry + `skipWhenOnly` removed |
| `base` is not mutated | `::test_base_is_not_mutated` | direct call | deep copy equality |
| A non-mapping base is a blocker, not an `AttributeError` | `::test_a_base_that_is_not_a_mapping_is_a_blocker_not_an_attribute_error` | direct call | `invalid-base-config`, `config == {}` |
| `review_environment` | `::test_review_environment_matches_the_runners_env_file_order`, `::test_review_environment_adds_the_operator_ceiling` | direct call | exact key order and values, no mutation |

### §4 the runner's bytes do not change (W2.2)

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| The three written files stay byte-identical | `test_review_golden.py::test_written_review_files_match_the_recorded_bytes` (8 cases) | real `Runner.execute` with a recording `runner.command`; capture at `docker create` (`--env-file` → `env.parent`) | `review-config.yaml`, `local-review-pipeline`, `review-env` bytes |
| Two chains without backups keep `allowFallback: false` | `::test_two_chains_without_backups_record_no_fallback` | read the recorded fixture | `allowFallback: false`, two `modelChain:` entries |
| An empty pipeline writes no pipeline file | `::test_empty_pipeline_writes_no_pipeline_file` | same harness | `local-review-pipeline` absent |
| Refusals keep the blocked step's sentence | `::test_refusals_block_with_the_recorded_message` (5 cases) | same harness, read `run["steps"]` | `step["state"] == "blocked"`, `step["message"]` |
| No fixture holds a credential | `::test_golden_env_values_are_sentinels` | read the recorded `review-env` files | every value in an allow-list, `synthetic-review-key` present |
| The routes file is the recorded shape | `::test_recorded_pipeline_file_is_json_routes` | read the fixture | `reviewer`/`reviewer-2` with model/target/source |

Cases: `empty-pipeline`, `one-chain`, `two-chains-with-backups`, `two-chains-without-backups`,
`registered-provider` (the base registers `acme` with `envIndex: 3`), `ceiling-set`,
`ceiling-unset` (sections present), `mode-instructions-set` (the base already sets
`modeInstructions.Review`), and the refusals `refusal-agent-conflict`,
`refusal-provider-not-api-key`, `refusal-provider-not-registered`,
`refusal-missing-credential`, `refusal-no-review-secrets`.

Amendment (escalation receiver, after W2): W1.2 asserted `allowFallback is True` for
`two_chains()` — two chains of one model each, no backup slot — but the baseline runner writes
`allowFallback=any(len(chain) > 1 for chain in chains)` (`review_pipeline.py:82` at `d5a547e`),
so that assertion quietly changed what a run writes. It now asserts `is False`,
`::test_allow_fallback_is_true_only_when_a_chain_has_a_backup` pins both halves, and
`two-chains-without-backups` is recorded byte for byte from a `d5a547e` worktree (the other 12
cases re-recorded identically there); baseline proof and both runs are in
`.ignorelocal/evidence/0001-editor-api-wave-plan/w1-amend-allowfallback.txt`.

Re-record (only from a deliberate contract change recorded in the plan):

```sh
PYTHONPATH=. uv run python tests/test_review_golden.py --record
```

### §3 editor API (`localci/editor_api.py`, W4)

Invocation for every row: a `fastapi.testclient.TestClient` over the real `create_app` with the
Tailscale identity and the dashboard origin, `controller.github.branch_tip`/`.content` faked.
See `tests/editor_support.py`.

| Contract | Test | Observable |
|----------|------|------------|
| `EDITOR_CONTRACT` and `GET /` shape (§3, D14) | `test_editor_api.py::test_index_reports_the_contract_and_a_stub_editor_state`, `::test_the_editor_state_stub_is_the_installed_function` | `{"contract": 1, "editor": {state, detail, contract}}` with the `not-running` stub |
| Off means absent (D8, §1.1) | `::test_the_add_on_decides_whether_a_route_exists` (6 routes) | **on**: the route's own status; **off**: `404` and the same body as an unknown path |
| Unknown repository | `::test_an_unknown_repository_is_404_unknown_repo` | `404` `unknown-repo` on the load and the effective route |
| `GET /repos` (§3) | `::test_repos_lists_modes_reviewers_threshold_and_no_blockers`, `::test_repos_names_the_reviewers_in_words` | item keys, `mode` off/watch/run, `reviewers` none/base/my-ci, `threshold`, `blockers` |
| Blockers only for the current revision | `::test_repos_shows_blockers_only_for_the_current_revision` | the recorded blocker appears at the saved revision and disappears after a save |
| The load route (§3, D10) | `::test_the_load_route_reads_the_base_file_at_the_default_branch_tip`, `::test_the_load_route_records_the_last_load` | answer shape, `baseText`, `base{branch,commit,present,error}`, GitHub arguments, the `editor_load` record |
| A 404 base file | `::test_the_load_route_reports_an_absent_base_file` | `present: false`, `error: null`, record updated |
| Unusable base files (D10) | `::test_the_load_route_reports_a_base_file_over_512_kib`, `::test_the_load_route_reports_a_base_file_that_is_not_utf8`, `::test_the_load_route_reports_any_other_github_failure` | `baseText: null`, `present: true`, `error` set |
| A failing tip read (D10, F4) | `::test_the_load_route_reports_a_branch_tip_failure` | `200` not a 500, `baseText: null`, `present: false`, `error` set, record `present: false` |
| `effective` reads no network, `409 not-loaded` | `::test_effective_reads_no_network_and_answers_the_last_load_base`, `::test_effective_is_409_not_loaded_before_a_load` | answer shape, `base` from the load record, no GitHub call |
| The done-when save (E2) | `::test_the_done_when_save_stores_the_keys_answers_a_revision_and_audits_it` | stored config, new revision, one `save-review`/`ok` row, actor `tailscale:<login>`, key names only |
| The empty pipeline round-trips (friend spec §3.2, F1) | `::test_a_settings_only_save_keeps_the_empty_pipeline_the_load_route_answered`, `::test_effective_previews_base_reviewers_with_an_empty_pipeline`, `::test_an_operator_can_remove_the_last_reviewer` | `200` for the pipeline the load route answered, stored `review_pipeline == []`, one `save-review`/`ok` row naming the setting or `review_pipeline` + `reviewer`; base reviewers stay `origins.agents` `base` with no model keys |
| `409 stale` carries the current revision | `::test_a_repeated_save_with_the_old_revision_is_stale` | `{"code": "stale", "revision": <current>}` |
| `409 read-only` (D7) | `::test_a_save_on_a_watched_repository_is_read_only` | code, stored config unchanged |
| `review_key_updates` refused (D7) | `::test_review_key_updates_are_refused_at_the_editor_route` | `422` `invalid`, nothing stored |
| A `persist_repo_config` refusal passes through (D8) | `::test_a_persist_refusal_passes_through_with_its_status_and_text` | `400` `refused` with the function's own sentence |
| One repository per path (S6) | `::test_a_save_for_another_repository_never_touches_the_first` | the first repository's stored config is unchanged |
| `key-audit` both ways (D13) | `::test_key_audit_records_a_stored_key_without_its_value`, `::test_key_audit_refuses_a_name_that_is_not_stored`, `::test_key_audit_refuses_a_name_outside_the_secret_pattern` | `set-key`/`ok`, `422` `invalid` + `key-audit`/`refused:invalid`, no value in the answer or the row |
| A bearer agent token is not a session | `::test_a_bearer_agent_token_is_not_a_dashboard_session` | `/api/agent/v1/repos` `200` with the token alone; `GET /` `403 {"detail": "Open this dashboard through its private Tailscale HTTPS URL"}` without the identity header, `200` with it |
| Origin on writes (§1.1) | `::test_a_write_with_the_wrong_origin_is_403`, `::test_a_write_without_an_origin_is_refused_like_every_dashboard_route` | `403 Invalid request origin`; an empty `Origin` gets the same status and body as `/api/sync` with the same header, nothing stored, and the dashboard origin is accepted |

### §3.2 the two halves of the contract (W4)

| Contract | Test | Observable |
|----------|------|------------|
| `EDITOR_CONTRACT == contract.json` (§3.1) | `test_editor_contract.py::test_the_contract_number_is_the_recorded_one` | `1` on both sides |
| Every route of this plan is recorded | `::test_every_route_of_this_plan_has_a_recorded_answer` | `my-ci/{effective,index,key-audit,repo,repos,review}.json` |
| The recorded answers equal the live answers | `::test_the_recorded_answers_equal_the_live_answers`, `::test_the_recorded_save_answers_a_new_revision` | `resp.json()` parsed-equal to each fixture, driven in a fixed order |
| `mergecraft/` waits for plan 0003 | `::test_the_mergecraft_directory_waits_for_plan_0003` | the directory holds `.gitkeep` only; the README says plan 0003 |
| No fixture holds a credential | `::test_no_fixture_holds_a_value_that_looks_like_a_credential` | credential-shaped patterns and `synthetic-review-key` absent |

The `my-ci/` answers were recorded in W1 from the locked contract, not from an
implementation: the base text, settings and pipeline are the constants of
`tests/editor_support.py`, the config is what `configure_pipeline` produces today plus the
forced settings, and the two revisions are D6's canonical-JSON hashes computed independently
(`a4ff1559f95837bf` for the stored settings, `c3b1cdadbfd1fc9a` after the save). W4.2
re-recorded all six answers through the live API from the synthetic repository with
`.ignorelocal/evidence/0001-editor-api-wave-plan/w4-2-record.py`; every file is byte-identical
to the committed one, so no fixture changed and no ambiguity was found. These files are the
source of record: mergeCraft copies `my-ci/` byte for byte to
`tests/friend/hosted/contract/my-ci/` in its own checkout (friend spec §3.2), which the
fixtures' `README.md` now states.

### W1 amendments at W4.R (2026-12-08)

Three W1 assertions encoded a misreading of the harness or the deployment mode, not a
product contract. Only these three changed; every other assertion is as written in W1.

- `test_a_save_on_a_watched_repository_is_read_only`: `REPO_CONFIG["o/watch"]` had no
  `review_pipeline` key, so the "nothing was written" assertion raised `KeyError` after the
  `409 read-only` half had passed. The stored fixture now carries `"review_pipeline": []`
  (the other three entries already had every key their tests read).
- `test_a_bearer_agent_token_is_not_a_dashboard_session`: `editor_harness(login=None)` also
  deletes `LOCALCI_TAILSCALE_LOGIN`, which makes the middleware refuse every request before
  the route, so the "with the dashboard identity" half could never pass. The test now keeps
  the login configured and omits only the default identity header through the new
  `editor_harness(identity_header=False)` parameter, and asserts the exact Tailscale sentence,
  the `200` with the header, and that `/api/agent/v1/repos` still answers with the token alone.
- `test_a_write_without_an_origin_is_accepted_like_every_dashboard_route`: in this deployment
  (login configured, no login session) `enforce_dashboard_access` requires `Origin` to equal
  `controller.base_url` on every dashboard write, so an empty `Origin` is `403`. Renamed
  `::test_a_write_without_an_origin_is_refused_like_every_dashboard_route`; it asserts the
  editor write is refused with exactly the status and body of `/api/sync` under the same
  header, that nothing was stored or audited, and that the dashboard origin is accepted —
  the observable it was meant to pin (editor routes obey the dashboard write checks).

## Marker inventory

| File | Marker | Greens | Tests |
|------|--------|--------|-------|
| `test_review_golden.py` | none (characterisation) | — | 17 |
| `test_effective_review.py` | none — removed by W2.R (`xfail(strict=False)` `green after W2` before) | — | 28 |
| `test_editor_model.py` | none — removed by W3.R (`xfail(strict=False)` `green after W3: localci.editor_model does not exist yet` before) | — | 56 |
| `test_editor_store.py` | none — removed by W3.R (`xfail(strict=False)` `green after W3: the editor_audit table and its accessors do not exist yet` before) | — | 9 |
| `test_editor_api.py` | none — removed by W4.R (module `xfail(strict=False)` `green after W4: localci.editor_api does not exist yet` before) | — | 33 |
| `test_editor_contract.py` | none — removed by W4.R (per-test `xfail(strict=False)` `green after W4: localci.editor_api does not exist yet` on the three route-driven tests before) | — | 6 |

No strict marker, no bare skip, no body-less placeholder. `Wn.R` removes the markers of its
wave and runs the file as ordinary tests; `test_editor_contract.py`'s three structural checks
(recorded-answer inventory, `mergecraft/` directory, credential scan) are unmarked because they
pass on the baseline.

## W2.R reconciliation (2026-12-08)

The module `xfail` marker of `test_effective_review.py` is gone; nothing else changed in the
file. Run as ordinary tests: `uv run pytest -q tests/test_effective_review.py
tests/test_review_golden.py` → **45 passed** (`test_effective_review.py` 28, `test_review_golden.py`
17), no xfail, xpass or skip. The untouched review suites — `tests/test_review_startup.py`,
`tests/test_review_policy.py`, `tests/test_review_permissions.py`,
`tests/test_settings_and_sources.py` → **120 passed**. Project gates: ruff and format clean,
`pyright -p pyproject.toml` 0 errors. Full `uv run pytest -q` → **2194 passed, 1 skipped, 100
xfailed** (the W3/W4 cases). Evidence:
`.ignorelocal/evidence/0001-editor-api-wave-plan/w2-r.txt`.

The `allowFallback` amendment above is unchanged by this wave; the code follows the assertion
(`5fd2964`).

## W3.R reconciliation (2026-12-08)

The module `xfail` markers of `test_editor_model.py` and `test_editor_store.py` are gone; the
only other change in those two files is the docstring sentence that said the tests were red
until W3. No assertion, fixture or id changed. Run as ordinary tests:
`uv run pytest -q tests/test_editor_model.py tests/test_editor_store.py` → **65 passed**
(`test_editor_model.py` 56, `test_editor_store.py` 9), no xfail, xpass or skip. The review and
dashboard contracts, unedited — `tests/test_review_golden.py`, `tests/test_effective_review.py`,
`tests/test_review_startup.py`, `tests/test_review_policy.py`, `tests/test_review_permissions.py`,
`tests/test_settings_and_sources.py`, `tests/test_agent_access.py`, `tests/test_dashboard.py` →
**328 passed**. Project gates: ruff and format clean, `pyright -p pyproject.toml` 0 errors. Full
`uv run pytest -q` → **2259 passed, 1 skipped, 34 xfailed, 1 xpassed**. The one xpass is
`test_editor_api.py::test_a_write_with_the_wrong_origin_is_403`: its last assertion reads the
new `Store.editor_audit`, which exists from W3, and the `403` is the existing middleware's, so it
passes on its own merits and stays counted under the W4 marker for W4.R to remove. Evidence:
`.ignorelocal/evidence/0001-editor-api-wave-plan/w3-r.txt`. W4 markers (`test_editor_api.py`,
`test_editor_contract.py`) remain for their own `Wn.R`.

## W4.R reconciliation (2026-12-08)

The module `xfail` marker of `test_editor_api.py` and the three per-test markers of
`test_editor_contract.py` are gone; the only other changes in those two files are the three
W1 amendments above and the docstring sentences that named the marker. Run as ordinary tests:
`uv run pytest -q tests/test_editor_api.py tests/test_editor_contract.py` → **38 passed**
(`test_editor_api.py` 32, `test_editor_contract.py` 6), no xfail, xpass or skip. W4.2
re-recorded `my-ci/` through the live API: all six answers byte-identical. Full command list,
all clean: `uv run ruff check .` (0), `uv run ruff format --check .` (195 files),
`uv run pyright -p pyproject.toml` (0 errors), `uv run pytest -q` → **2294 passed, 1 skipped,
0 xfailed** (the skip is `tests/test_updater.py:204`, root-only and pre-existing),
`node --check localci/static/app.js` (ok), `node --test tests/*.mjs` → **93 pass 0 fail**,
`npm --prefix tests/browser test` → **164 passed**. Evidence:
`.ignorelocal/evidence/0001-editor-api-wave-plan/w4-r.txt`,
`.ignorelocal/evidence/0001-editor-api-wave-plan/w4-2-fixtures.txt`.

## WV escalation amendments (2026-12-08)

WV finding F3: a W1 case certified the F1 defect and no route test drove the empty pipeline. Only
these five changes were made; every other assertion is as written in W1.

- `test_editor_model.py::test_pipeline_refuses_chains_outside_the_contract` loses its `no-chains`
  case: friend spec §3.2 makes the pipeline "a list (at most 16) of chains" with no minimum, so
  `[]` is a valid state (the load route answers `"pipeline": []`), not a refusal.
- `::test_pipeline_accepts_the_empty_pipeline_the_load_route_answers` replaces it: `model_validate([])`
  is valid and dumps to `[]`, which `model_construct` was previously needed to fake.
- `test_editor_api.py::test_a_settings_only_save_keeps_the_empty_pipeline_the_load_route_answered`
  drives the round trip (load → save the answered `[]` with a changed `failureThreshold`) that F1
  broke: `200`, stored `[]`, a new revision, one `save-review`/`ok` row naming the setting.
- `::test_effective_previews_base_reviewers_with_an_empty_pipeline` previews `pipeline: []` over a
  base holding a plain `reviewer`: `200`, no blockers, `origins.agents` `base`, no model keys.
- `::test_an_operator_can_remove_the_last_reviewer` loads, saves a pipeline, loads again, saves
  `[]`: `200`, stored `[]`, and the `review_pipeline` + `reviewer` audit pair.

Red run and the executor's expectations: `.ignorelocal/evidence/0001-editor-api-wave-plan/w4-f1-red.txt`.

WV finding F4: D10 covers "any other failure", but the load route awaits `branch_tip` outside
the file-read `try`, so a GitHub error there escapes as a bare 500. Added (tests only, red)
`test_editor_api.py::test_the_load_route_reports_a_branch_tip_failure`: with
`branch_tip` = `AsyncMock(side_effect=GitHubError(502, "GET", "repos/o/r"))`,
`GET /repos/o/r` answers `200`, `baseText: null`, `base.branch == "main"`,
`base.present is False`, a non-empty `base.error`, and `editor_load("o/r")["present"] is False`
(today the exception propagates out of the route at `editor_api.py:236`). `base.commit` is left
to the implementation. Evidence: `.ignorelocal/evidence/0001-editor-api-wave-plan/w4-f4-red.txt`.

## PR #103 review round 1 amendments (2026-12-08)

Two mergeCraft review follow-ups confirmed by the operator, tests only (red on `767df27`).
The executor's expectations and the red output are in
`.ignorelocal/evidence/0001-editor-api-wave-plan/pr103-red.txt`.

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| `baseText` is at most 512 KiB on `POST …/effective`, refused before any parse (spec §3, F8) | `test_editor_api.py::test_effective_refuses_a_base_text_over_512_kib` | load `o/r`, then `POST …/effective` with `baseText` of exactly `MAX_BASE_BYTES + 1` UTF-8 bytes (multi-byte characters, 262145 characters) and `yaml.safe_load` monkeypatched to raise | `422`, `code == "invalid"`, `detail == "The base configuration is larger than 512 KiB"`; the parser is never reached |
| The cap is a maximum: exactly 512 KiB is accepted (F8) | `::test_effective_accepts_a_base_text_of_exactly_512_kib` | `POST …/effective` with a valid mapping padded by a comment to exactly `MAX_BASE_BYTES` UTF-8 bytes, `pipeline: []`, `yaml.safe_load` spied | `200`, `blockers == []`, `origins.agents == {"reviewer": "base"}`, the base reviewer in `config`, one parse of the text the body sent |
| A review save keeps non-review keys written in the window (F9) | `::test_a_review_save_keeps_a_configure_change_that_landed_in_the_window` | load `o/r` after seeding non-default `workflows`/`auto_merge`/`lanes`/`github_actions_pause`; the Configure-style `UPDATE repos SET config=?` runs inside a `persist_repo_config` wrapper, i.e. after the route's read and before `BEGIN IMMEDIATE`; `PUT …/review` with the revision read before it and `failureThreshold: trivial` | `200`, new revision; the stored config holds the new review keys **and** the window's `workflows`, `auto_merge`, `github_actions_pause: true` and lane (the seeded values are not written back) |

F9's window is injected rather than written before the request: `save()` reads the row at
request time, so a pre-request `UPDATE` is read by the route and preserved on the current
code (a vacuous pass). Seeding the row first makes the request read the old values, and the
wrapper places the write in the window the revision check does not cover.
`::test_a_repeated_save_with_the_old_revision_is_stale` is unchanged: the new path must not
weaken the revision check for the eight review keys.

## Baseline red/green split (W1.7)

Command: `uv run pytest -q tests/test_review_golden.py tests/test_effective_review.py
tests/test_editor_model.py tests/test_editor_store.py tests/test_editor_api.py
tests/test_editor_contract.py` → **18 passed, 127 xfailed, 0 xpassed, 0 errors** in 2.9 s.
Evidence: `.ignorelocal/evidence/0001-editor-api-wave-plan/w1-red.txt`. With the W2 amendment
(the `allowFallback` case and its golden case, above) the same command reports **20 passed,
128 xfailed, 0 xpassed, 0 errors**.

**Passing on the baseline (characterisation):**

- all 15 assertions of `test_review_golden.py` (the recorded bytes, the five refusal sentences,
  the env allow-list, the routes file);
- `test_editor_contract.py::test_every_route_of_this_plan_has_a_recorded_answer`,
  `::test_the_mergecraft_directory_waits_for_plan_0003`,
  `::test_no_fixture_holds_a_value_that_looks_like_a_credential` — structural guards over the
  fixture directory that the rest of that file makes meaningful.

**Failing on the baseline (expected):** every other test, because
`localci.review_config`/`editor_model`/`editor_api` do not exist (an `ImportError` in the test
body, caught by the non-strict marker) or because the route answers `404`/`422` where the
contract needs the route's own answer, or because `editor_audit`/`editor_load` are missing. The
review suites the plan must not change (`test_review_policy.py`, `test_review_permissions.py`,
`test_settings_and_sources.py`, `test_review_startup.py`) are untouched and still pass.

## Shapes this file pins where the plan leaves them to W1

The plan fixes behaviour but not every Python name. W1 chooses these, and the implementation
waves must match them (the tests are the contract):

- `review_config`: `FORCED: tuple[(key, value, reason)]`; `EffectiveReview` with attributes
  `config`, `provider_env`, `routes`, `origins`, `fixed`, `blockers`; `origins.agents` and
  `origins.keys` are attribute maps; a blocker has `code`, `message`, `agent`, `slot`; a `fixed`
  entry has `key`, `value`, `reason`; `review_environment(provider_env, timeout, token_ceiling)`
  returns the whole `docker --env-file` mapping in the runner's current order, with
  `MERGECRAFT_TOKEN_BUDGET` last when a ceiling is set.
- `review_config.fixed`: the exact reason sentences are recorded in
  `test_effective_review.py::FIXED` (D5 says they are fixed in W1). `MERGECRAFT_RUN_TIMEOUT_S`
  and `modeInstructions.Review` carry `value=None`: the function has no timeout and no commit
  pair, so the runner fills both, and the operator-facing reason says so.
- `review_config` with a non-mapping base: `config == {}` so the API can still render an
  `Effective`, plus one `invalid-base-config` blocker whose message is the top-level sentence.
- `editor_model`: `settings_from_config(config)` and `pipeline_from_config(config)` accept a
  `RepoConfig` or a stored config dict; `review_keys(settings, pipeline)` returns the eight
  snake-case `RepoConfig` keys; `review_revision(config)` accepts either; `MyCiPipeline`
  validates a bare list (`model_validate([...])`, `model_dump()` is that list) because friend
  spec §3.2 makes the pipeline a list.
- `store`: `record_editor_audit(actor, repo, action, changed, result)`,
  `editor_audit(repo)`, `record_editor_load(repo, record)`, `editor_load(repo)`. `editor_audit`
  rows carry the spec §2 columns; `changed` may be returned as the stored JSON text or as a
  list (the tests normalise), because the plan does not fix which.
- `editor_api`: `editor_state()` takes no arguments; `key-audit` answers `{"ok": true}`; the
  load answer's `base.present` is `true` for a file that exists but is over 512 KiB, is not
  UTF-8 or failed on GitHub — only a 404 is `false` (D10 names only the 404).
- `GET /repos` lists repositories sorted by name, as the recorded answer does.

## Open points worth an operator's eye

1. `fixed` for `MERGECRAFT_RUN_TIMEOUT_S` and `modeInstructions.Review` carries `value=None`.
   D5 lists both entries but the signature of `effective_review_config` knows neither number
   nor commit, so the value cannot be computed there. If the plan wants the numbers in
   `fixed`, `review_environment` or the API must supply them and this line changes in W2.R.
2. The plan does not say whether a refused save writes an audit row. The `result` vocabulary
   (`'refused:<code>'`) suggests it may, so the tests assert rows only where D13 fixes them
   (`key-audit`) and where the done-when names them (`save-review`/`ok`).
3. `review_key_updates` is refused "in the body" (D7); the request is sent at the top level,
   which is the only place a client could put it.
