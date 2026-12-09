# Test plan — the editor container and the proxy to its socket (plan 0003)

**Plan:** `.ignorelocal/waves/0003-editor-service-proxy-wave-plan.md` · **Spec:** §5, §6 ·
**Friend spec:** §2, §3.1, §3.3, §4 · **Owner:** `test-creator` · **Baseline:**
`5efdde2` (plan 0001 merged; plan 0002 not required).

This is the test-first suite for W1. The proxy and the service do not exist on the baseline,
so the tests import `localci.editor_proxy` inside their bodies and fail with an `ImportError`
while collection stays clean. The structural `test_editor_compose.py` cases fail on the
missing `editor` service; `test_editor_contract.py` is green except the one route-driven
`index` case that carries a non-strict expected failure until W3.

All traffic is local: an in-process ASGI stub on a temporary Unix socket, no Docker, no
network, no `LOCALCI_TOKEN_FILE`. Fixture values are synthetic (`owner@example.com`,
`hosted-stub-token`, `sekrit-hosted-token`). The stub copies mergeCraft's recorded answers
from `tests/fixtures/editor-contract/mergecraft/`, which plan W1 copied byte for byte from
`alexhawat/mergeCraft` `main` `7e5f0646` (`tests/friend/hosted/contract/`); W0.5 records that
source. No fixture is provisional.

## Where things are

| Path | What |
|------|------|
| `tests/editor_stub.py` | the hosted editor stub: Unix socket in a thread, token file, recorded answers, static files, switches |
| `tests/fixtures/editor-contract/mergecraft/` | mergeCraft's recorded `contract.json` and `compute/*.json` |
| `tests/fixtures/editor-stub-static/` | three static files the stub serves with friend spec §4 headers |
| `tests/test_editor_compose.py` | W1.2 spec §5.1 and D1-D2 |
| `tests/test_editor_state.py` | W1.3 the four states, the cache, the CLI |
| `tests/test_editor_proxy.py` | W1.4-W1.6 compute, static, closed states, token secrecy |
| `tests/test_updater.py` | W1.7 the guarded editor block in the helper script |
| `tests/test_setup_wizard.py` | W1.7 the deploy plan with the add-on on and off |
| `tests/test_doctor_editor.py` | W1.7 the doctor row for each state |
| `tests/test_editor_contract.py` | W1.7 the recorded mergeCraft answers name contract 1 |

## Contracts → tests

### §5.1 the service (`compose.yaml`, `Dockerfile.review`, W2)

| Contract | Test | Invocation | Observable |
|----------|------|------------|------------|
| The `editor` service is the spec lines verbatim | `test_editor_compose.py::test_the_editor_service_is_the_spec_lines_verbatim` | `yaml.safe_load(compose.yaml)` | image, profile, entrypoint (with `${LOCALCI_URL:-http://localhost:8787}`), user, `network_mode: none`, `read_only`, `cap_drop`, `no-new-privileges:true`, tmpfs, the one volume, memory, cpus, pids, restart |
| The container holds nothing else | `::test_the_editor_gets_nothing_but_its_own_volume` | same | no `environment`, `env_file`, `secrets`, `ports`, `privileged`, `build`; no Docker socket, data volume or token file in `volumes` |
| The app mounts the volume read-only; nobody else mounts it | `::test_only_the_app_mounts_the_editor_run_volume_read_only` | same | `editor-run:/run/editor:ro` in `app`, `editor-run` in the top-level `volumes`, exactly two mounters |
| `Dockerfile.review` creates the directory owned by `mergecraft` | `::test_the_review_image_creates_the_directory_with_the_editor_owner` | read the file | D2's `install -d` line |

### §5.3 state (D10-D12, W3)

Invocation: `EditorProxy(directory, clock=…)` over a real `EditorStub`; the command cases run
`python -m localci.editor_proxy --state`.

| Contract | Test | Observable |
|----------|------|------------|
| `ready` with contract 1 | `test_editor_state.py::test_ready_reports_contract_one` | `{"state": "ready", "detail": "", "contract": 1}`; the token went as `Bearer` |
| A missing socket | `::test_missing_socket_is_not_running` | `not-running`, detail "The editor socket is not there" |
| A refusing socket | `::test_refusing_socket_is_not_running` | `not-running`, detail "The editor socket refused the connection" |
| `meta` 404 | `::test_meta_404_is_image_too_old` | `image-too-old`, detail "The review image has no hosted editor" |
| Another contract number | `::test_another_contract_is_contract_mismatch` | `contract-mismatch`, `contract == 7`, both numbers in the detail |
| `401` after one re-read | `::test_wrong_token_is_not_running_after_one_reread` | `not-running`, 401 in the detail, exactly two `meta` calls |
| A timeout | `::test_slow_meta_is_not_running` | `not-running`, detail "The editor did not answer" |
| Any other answer | `::test_another_answer_is_not_running` | `not-running`, the status in the detail |
| The 5 s cache with an injected clock | `::test_the_state_is_cached_for_five_seconds` | one probe inside 5 s, a second after 5.1 s |
| A restarted stub is picked up | `::test_a_restarted_editor_is_picked_up_with_its_new_token` | `ready` again, the new token on the wire |
| An empty or overlong token is refused | `::test_an_empty_or_overlong_token_is_refused` (2 cases) | `not-running`, token detail, no probe forwarded |
| `GET /api/editor/v1` reports the state | `::test_the_editor_api_reports_the_state` | `200`, `editor.state == "ready"`, `contract == 1` |
| `--state` prints one JSON line | `::test_the_state_command_prints_one_json_line` | exit 0, one line, exactly `addon`/`state`/`detail` |
| `--require-addon` exit codes | `::test_require_addon_exits_three_when_the_add_on_is_off`, `::test_require_addon_exits_zero_when_the_add_on_is_on` | 3 / 0 |

### §6 compute (D4-D5, D9, W3)

Invocation: `fastapi.testclient.TestClient` over the real `create_app` with
`LOCALCI_EDITOR_DIR` pointing at the stub, the Tailscale identity and the dashboard origin.

| Contract | Test | Observable |
|----------|------|------------|
| Every name of D4 forwards to its route with only the two headers | `test_editor_proxy.py::test_every_compute_name_reaches_its_route_with_two_headers` (7 names) | 200; `POST`; the mapped path; `Authorization: Bearer <token>`; `Content-Type: application/json`; the body; no cookie, CSRF, origin, Tailscale or planted header |
| `meta` is a `GET` with no body | `::test_meta_is_a_get_with_no_body` | `GET /api/hosted/meta`, empty body, token only |
| `stage-schema` keeps its id in the body | `::test_stage_schema_carries_its_id_in_the_body` | `POST /api/hosted/stages/schema`, `{"id": "my-ci"}` |
| An invalid stage id is refused | `::test_an_invalid_stage_id_is_refused` (5 cases) | `422 invalid`, nothing forwarded |
| An unknown name | `::test_an_unknown_compute_name_is_404_and_nothing_is_forwarded` | `404 unknown-compute`, nothing forwarded |
| A non-JSON body | `::test_a_non_json_body_is_415` | `415 not-json`, nothing forwarded |
| A body over 1 MiB | `::test_a_body_over_one_mib_is_413` | `413 too-large`, nothing forwarded |
| A timeout | `::test_a_slow_editor_is_503` | `503 editor-unavailable` |
| An answer over 8 MiB | `::test_an_answer_over_eight_mib_is_502` | `502 editor-bad-answer` |
| The upstream's `409` and body pass through | `::test_an_upstream_refusal_passes_through_unchanged` | `409`, the same JSON, no `X-Upstream` or `Set-Cookie` |
| A wrong origin | `::test_a_wrong_origin_is_refused_before_the_socket_is_touched` | `403`, zero requests at the stub |
| A missing CSRF token | `::test_a_missing_csrf_token_is_refused_before_the_socket_is_touched` | `403`, zero requests; with the token, `200` |
| An agent bearer token is not a session | `::test_an_agent_bearer_token_does_not_open_compute` | `401`, zero requests |

### §6 static and the CSP (D6-D8, W3)

| Contract | Test | Observable |
|----------|------|------------|
| Status, body and the copied headers | `::test_static_files_carry_the_upstream_policy_and_cors` | 200, the file, `Content-Type`, the upstream CSP, `Access-Control-Allow-Origin: *`, `nosniff`, `no-store`; no cookie upstream |
| `HEAD` has no body | `::test_static_head_has_no_body` | 200, empty body |
| Bad paths | `::test_static_paths_outside_the_rule_are_refused` (`..`, `%2e%2e`, 201 chars, backslash) | 404/405, nothing forwarded |
| Read-only | `::test_static_is_read_only` | `POST` 405, nothing forwarded |
| No session, but Tailscale still checked | `::test_static_needs_no_session_but_still_checks_tailscale` | 200 without a session; 403 with a wrong login and nothing forwarded |
| The dashboard CSP is unchanged everywhere else | `::test_the_dashboard_csp_is_unchanged_everywhere_but_the_static_proxy` | byte-equal CSP on `/`, `/static/app.js`, `/api/state`, `/api/editor/v1`, the proxy's 404 and 503 |

### Off, non-ready and secrets (D9, D11, W3)

| Contract | Test | Observable |
|----------|------|------------|
| Off means absent | `::test_with_the_add_on_off_every_route_is_404` | `404` on the API, `meta`, compute and static; no stub request |
| A stopped editor | `::test_a_stopped_editor_is_503_not_running_on_both_routes` | both routes `503`, `editor-unavailable`, `state == "not-running"` |
| Each non-ready state | `::test_each_non_ready_state_refuses_both_routes` (`image-too-old`, `contract-mismatch`) | both routes `503` with that state; nothing forwarded |
| The token never leaves | `::test_the_token_never_reaches_a_log_or_a_response` | the token absent from `caplog`, every body and every header |

### Operations (D12-D14, W4)

| Contract | Test | Observable |
|----------|------|------------|
| `SCRIPT` ends with the guarded block | `test_updater.py::test_the_helper_script_ends_with_the_guarded_editor_block` | the block is the tail; `SERVICES` stays `("app", "worker")` |
| Add-on on starts the editor | `::test_the_editor_block_starts_the_editor_when_the_add_on_is_on` | both commands ran; exit 0 |
| Add-on off does nothing | `::test_the_editor_block_does_nothing_when_the_add_on_is_off` | the state command ran, the editor command did not; exit 0 |
| A failing editor start does not fail the update | `::test_a_failure_to_start_the_editor_does_not_fail_the_update` | exit 0, both commands, a line mentioning the editor |
| Deploy starts the editor only on | `test_setup_wizard.py::test_local_target_starts_the_editor_only_when_the_add_on_is_on` | the `--profile mergecraft up -d editor` command present/absent |
| A failing editor start does not fail setup | `::test_local_target_survives_an_editor_that_will_not_start` | lines returned, command present |
| A dry run records neither | `::test_a_dry_run_records_neither_editor_command` | no state or editor command |
| The doctor row for each state | `test_doctor_editor.py::test_the_doctor_row_names_each_state` (5 cases) | the state and the §7.4 command (or "off") |
| The doctor asks through compose | `::test_the_doctor_asks_the_state_command_through_compose` | `docker compose exec -T app python -m localci.editor_proxy --state` |
| No answer never fails the doctor | `::test_a_missing_answer_is_reported_without_failing_the_doctor` | `True`, "unknown" row |
| Every mergeCraft answer names contract 1 | `test_editor_contract.py::test_the_mergecraft_answers_name_contract_one` | `contract.json` and `meta.answer.json`; canonical JSON |

## Shapes this file pins where the plan leaves them to W3/W4

- `localci.editor_proxy.EditorProxy(directory, *, clock=time.monotonic, timeout=None)`:
  `async state() -> {"state", "detail", "contract"}`, `async compute(name, body)` and
  `async static(path)` used by the routes. Module constants `TIMEOUT_SECONDS` (10) and the
  1 MiB / 8 MiB caps; `editor_directory()` reads `LOCALCI_EDITOR_DIR`; `configured()` is the
  process-wide proxy `create_app` configures.
- `register_editor_proxy(app, controller, proxy)` registers the compute and static routes;
  `create_app` stores the proxy at `app.state.editor_proxy` and configures the module.
- `localci.editor_api.editor_state()` becomes `async` and delegates to the configured proxy;
  the index route awaits it. The recorded `my-ci/index.json` now holds the real `not-running`
  answer ("The editor socket is not there").
- The proxy's refusal bodies are `{"detail", "code"}` (plus `"state"` on
  `editor-unavailable`), matching the editor API.
- `localci.updater.EDITOR_BLOCK` is the guarded tail appended to `SCRIPT`; the tests run it
  under `sh` with a fake compose command.
- `localci.setup.doctor` prints one `mergeCraft editor: …` row after `docker compose ps`; the
  row never changes the doctor's return value.
- `localci.setup.targets.local.LocalTarget.deploy` asks the state command only in a non-dry
  run, after the health wait, and a failure to start the editor never raises.

## Marker inventory

| File | Marker | Greens | Tests |
|------|--------|--------|-------|
| `test_editor_state.py` | none | — | 16 |
| `test_editor_proxy.py` | none | — | 32 |
| `test_editor_compose.py` | none | — | 4 |
| `test_updater.py` | none (new cases fail on the missing `EDITOR_BLOCK`) | — | 4 new |
| `test_setup_wizard.py` | none (new cases fail on the missing deploy step) | — | 3 new |
| `test_doctor_editor.py` | none (new cases fail on the missing row) | — | 7 |
| `test_editor_contract.py` | `xfail(strict=False)` `green after W3` on `test_the_recorded_index_answer_equals_the_live_answer` | W3 | 1 |

The non-strict marker keeps the complete assertion; W3.R removes it and the test passes.

## Baseline red split (W1.7)

Command and output: `.ignorelocal/evidence/0003-editor-service/w1-red.txt`.

## W3.R reconciliation (2026-12-09)

The `xfail` marker on `test_the_recorded_index_answer_equals_the_live_answer` is gone; the two
plan-0001 stub assertions in `test_editor_api.py` now assert the real `not-running` answer and
the async state function. Run as ordinary tests:
`uv run pytest -q tests/test_editor_state.py tests/test_editor_proxy.py tests/test_editor_contract.py tests/test_editor_api.py tests/test_service.py tests/test_auth.py` → **194 passed**,
no xfail, xpass or skip. `tests/test_service.py` and `tests/test_auth.py` are unedited.
Evidence: `.ignorelocal/evidence/0003-editor-service/w3-r.txt`.

## W4.R reconciliation (2026-12-09)

No marker remained for W4; the W1.7 cases were ordinary tests after the implementation. Three
test-only adjustments: the stub delays its `meta` answer too (so the state timeout is real), the
`meta` probe test counts the state probe and the forwarded GET, and the doctor command assertion
includes the `-m` flag. Run: `uv run pytest -q tests/test_doctor_editor.py tests/test_updater.py
tests/test_setup_wizard.py` → **49 passed, 1 skipped** (the pre-existing root-only helper test).
Full command list: ruff and format clean, pyright 0 errors, `node --check` ok, `node --test`
93 pass 0 fail, `uv run pytest -q` → **2373 passed, 1 skipped**. Evidence:
`.ignorelocal/evidence/0003-editor-service/w4-tests.txt`, `w4-r-gates.txt`, `w4-r.txt`.
