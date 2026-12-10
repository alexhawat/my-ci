# Test plan — the review image bump and the editor state it reports

**Plan:** 0005 · **Spec:** §10 (review image), §5.3 (state) · **Decisions:** D1, D5, D6, D7 ·
**Owner:** `test-creator`

This is the contract-to-test map for the W1 red suite. The suite was written before W2 and
W3 exist: it collects and lints clean, the files it reads are the real repository files, and
the tests that pin the new revision, digest, label and state machine fail on the base revision
as expected. Every test whose behaviour a later wave adds carried a non-strict
`@pytest.mark.xfail(..., strict=False)` tagged with the wave that greens it; **all of those
markers were removed at W2.R and W3.R** and the tests below now run as ordinary tests
(no xfail, xpass, skip or todo). No test starts Docker, contacts github.com or a provider, or
reads `LOCALCI_TOKEN_FILE`.

Baseline for this plan: `main` @ `e9bdbce`. New pin from W0.2: mergeCraft
`f6599f88c683b52a972cac5097d599e9c467c5a2`, published image
`ghcr.io/alexhawat/mergecraft@sha256:5593f475942f63aca1672eb552c55e56c3d25641594fb7cb38ca718966cbcdd5`,
editor contract `1`, packet schema `1.23.0`.

## Where things are

| Path | What |
|------|------|
| `tests/test_review_image_pin.py` | new: the revision in its four places, the base digest, the unchanged Cosign block, the contract label on both review builds, the offline patch tests |
| `tests/test_editor_state.py` | extended: the label-driven `image-too-old`/`not-running` split, read through the dashboard API and `--state` |
| `tests/test_worker.py` | extended: the heartbeat reports `review_image`, refreshes it when the image id changes, throttles the probe, and survives a hung or failed probe (PR 112 findings MC-327ce2, MC-7e973e) |
| `tests/test_doctor_editor.py` | extended: the `image-too-old` row names the rebuild command |
| `tests/test_review_startup.py` | extended: `1.23.0` is an accepted evidence schema that preserves bound findings |
| `tests/test_review_evidence.py` | extended: an unknown or missing version still raises `Unsupported or missing evidence schema` |
| `tests/test_public_release.py` | adjusted: the public-defaults and fake-Docker build tests derive the revision from `scripts/build_review.sh` and tolerate the W3 contract probe |

## Contracts → tests

### §10 the pin, the base digest and the Cosign block (D1, D6)

Invocation: tests read `scripts/build_review.sh`, `Dockerfile.review`, `README.md` and
`patches/`; nothing is executed.

| Contract | Test | Observable |
|----------|------|------------|
| One 40-hex revision in `scripts/build_review.sh` (1), `Dockerfile.review` (2) and `README.md` (1) | `test_review_image_pin.py::test_the_revision_is_one_value_in_the_four_places` | every 40-hex value is `f6599f88…` |
| The old pin is gone | `::test_the_revision_is_not_the_previous_pin` | `6dc67ab3…` absent from all three files |
| The base image is the verified release, pinned by digest | `::test_the_base_image_is_digest_pinned_to_the_verified_release` | `ARG BASE_IMAGE=ghcr.io/alexhawat/mergecraft@sha256:5593f475…` and the pin pattern |
| Cosign image, identity, issuer and `--certificate-github-workflow-sha "$revision"` are unchanged | `::test_the_cosign_lines_are_byte_equal_to_the_baseline` | the four-line block exactly, one identity and one issuer occurrence |
| Both `Dockerfile.review` builds carry `--label org.my-ci.editor-contract=…` | `::test_both_dockerfile_builds_carry_the_editor_contract_label` | two review-build commands, each with `--label` and the key; the arm64 source build is not one |
| The contract is read before the build and verified after it | `::test_the_script_verifies_the_contract_after_the_build` | `--print-contract` before the first build and after the last, `--network none`, `--user mergecraft`, `[0-9]{1,4}`, a numeric compare |
| Every `patches/test_*.py` is copied and run with `--network=none` | `::test_every_patch_test_is_copied_and_run_without_network` | 14 files, all copied to `/opt/localci`, every RUN line that names one carries `--network=none` |

### §5.3 the state machine with the image label (D7)

Invocation: the real `create_app` with a seeded `worker_status` settings row and
`LOCALCI_EDITOR_DIR` pointing at a missing directory or a live `EditorStub`; the `--state`
cases run the real command in a subprocess over the same database.

D7 shape under test: `worker_status["review_image"] = {"id": str, "editor_contract": str|null}`.
A row without the label is `image-too-old` when the socket is absent; an explicit
`"review_image": null` (the worker says it could not inspect) is `not-running`; there being no
`review_image` key at all (an older worker) is `image-too-old`, and no row at all is
`not-running`; a label that is not a non-negative integer counts as missing; with a live
socket the label is irrelevant and `meta` decides `ready`/`contract-mismatch`.

| Contract | Test | Observable |
|----------|------|------------|
| Socket absent, no `review_image` / no label / null label | `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[no-review-image,no-label,null-label]` | `editor.state == "image-too-old"`, `contract is None` |
| Socket absent, explicit `"review_image": null` (could not inspect) | `::test_a_missing_socket_uses_the_reported_review_image_label[null-review-image]` | `not-running`, not `image-too-old`: the worker has no evidence for an old image |
| Socket absent, label not an integer | `::test_a_missing_socket_uses_the_reported_review_image_label[not-an-integer,float-string,float]` | `image-too-old` |
| Socket absent, label present | `::test_a_missing_socket_uses_the_reported_review_image_label[label-present]` | `not-running` |
| No status record | `::test_a_missing_socket_uses_the_reported_review_image_label[no-status-record]` | `not-running` (the raw row is absent, not merely empty) |
| The label never overrides `meta` | `::test_the_review_image_label_never_overrides_the_meta_contract` (contract 1/7 × label `None`/`"1"`/`"not-a-number"`) | `ready`+1 or `contract-mismatch`+7 |
| `--state` reports the same label-driven state | `::test_the_state_command_reports_the_same_label_driven_state` (the same table) | one JSON line, the same state as the API |
| The heartbeat carries the label and re-reads it on a new image id | `test_worker.py::test_the_heartbeat_reports_the_review_image_contract_label` | `worker_status.review_image == {"id": …, "editor_contract": "1"}` then `"2"`, at least two faked `docker … inspect` calls |
| The doctor row for a stale image names the rebuild | `test_doctor_editor.py::test_the_image_too_old_row_names_the_rebuild_command` | `mergeCraft editor: image-too-old. Rebuild it with scripts/build_review.sh, then start the editor service` |

The Docker call in the heartbeat test is faked at `asyncio.create_subprocess_exec` (the house
seam `tests/test_runner_regressions.py` uses); the fake answers `docker … inspect` for the
common `--format`/`-f` templates. No Docker daemon is reached. `_FakeProcess` also models a
failed exit, a pipe that never closes and `kill()`/`wait()` reaping, for the two review
findings below.

### Heartbeat robustness against a stuck, failed or repeated image probe (review of PR 112)

Two findings from the PR 112 review are pinned here, plus the throttled probe the operator
asked for while fixing them. All of these are ordinary tests — no expected-failure marker, no
skip — so they are **red on `4ac5ff8`** until the fix lands, and they cover the guards
themselves: deleting the timeout, dropping the throttle, or overwriting the record with a failed
read fails them.

The fix they target: `localci.controller.REVIEW_IMAGE_TIMEOUT = 5.0` and
`REVIEW_IMAGE_REFRESH_SECONDS = 30.0`; `read_review_image()` runs `docker image inspect` under
`asyncio.wait_for` and kills and reaps the process on timeout; a new `refresh_review_image()`
runs at most once per interval unless `LOCALCI_REVIEW_IMAGE` changed; a successful read replaces
`self.review_image`, a failed read keeps the last successful value, and a failed read after a
reference change (or before any success) records `None` — explicitly unknown.

| Contract | Test | Observable |
|----------|------|------------|
| The probe has a deadline and a refresh interval | `test_worker.py::test_the_review_image_probe_has_a_deadline_and_a_refresh_interval` | `REVIEW_IMAGE_TIMEOUT == 5.0`, `REVIEW_IMAGE_REFRESH_SECONDS == 30.0` |
| MC-327ce2: a hung `docker image inspect` is bounded by `REVIEW_IMAGE_TIMEOUT`, and the timed-out process is killed | `::test_a_hung_review_image_probe_does_not_stall_the_heartbeat` | with the constant monkeypatched to 0.05 s, a later heartbeat pass still advances `worker_status.heartbeat` within the `wait_for` bound, keeps the previous `review_image` id/label, and every fake that blocked `communicate()` was `kill()`ed |
| MC-7e973e: a non-zero exit keeps the last inspected image | `::test_a_failed_review_image_probe_keeps_the_last_label[nonzero-exit]` | after the second pass, `worker_status.review_image` is still `{"id": …, "editor_contract": "1"}`, not `null`; at least two probes ran |
| MC-7e973e: an `OSError` keeps the last inspected image | `::test_a_failed_review_image_probe_keeps_the_last_label[oserror]` | same observable, with `create_subprocess_exec` raising `FileNotFoundError` |
| The distinction: nothing inspected yet is still `null` | `::test_a_first_failed_review_image_probe_reports_no_image` | `review_image is None` in the first written record, so `editor_state()` can still answer `image-too-old` |
| An unchanged reference is inspected once, not on every two-second pass | `::test_a_long_refresh_interval_keeps_one_probe_across_heartbeat_passes` | with the interval at 600 s, a second pass advances `heartbeat` with `inspected == 1` and keeps the same record |
| A changed reference is inspected at once; a failed read of it is unknown | `::test_a_changed_review_image_ref_is_inspected_at_once_and_a_failure_is_unknown` | inside the 600 s interval the second pass does not probe (`inspected == 1`); after `LOCALCI_REVIEW_IMAGE` changes the next pass probes (`inspected >= 2`) and, failing, writes `review_image: null` — not the previous image's label |
| Explicit `review_image: null` is unknown, not an old image | `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[null-review-image]`, `::test_the_state_command_reports_the_same_label_driven_state[null-review-image]` | `not-running` with `contract is None`; `no-review-image` (key absent) and `no-label` (object without label) stay `image-too-old` |

The three earlier red tests (`test_a_hung_review_image_probe_does_not_stall_the_heartbeat` and
both `test_a_failed_review_image_probe_keeps_the_last_label` params) monkeypatch
`REVIEW_IMAGE_REFRESH_SECONDS` to 0.05 s next to `REVIEW_IMAGE_TIMEOUT`, so the second pass
really probes inside the bounded wait; the label test does the same so an image-id change is
still observed. `_FakeProcess.kill()` now also releases the `hang` event, so a timeout path that
kills before it reaps sees `communicate()` return instead of blocking on the same pipe again.

Current-code failure modes (observed at `4ac5ff8`, log
`.ignorelocal/evidence/0005-review-image-bump/pr112-throttle-red.log`): the constants test raises
`AttributeError` (neither constant exists); the hung case raises `TimeoutError` from the 8 s
`asyncio.wait_for` around the pump — the heartbeat never writes its second record because
`await proc.communicate()` never returns; both failed-probe cases assert `None == {"id": …,
"editor_contract": "1"}`, because `heartbeat` assigns the `None` of a failed read over
`self.review_image`; the long-interval case sees `inspected == 2`; the changed-reference case
sees `inspected == 2` before the reference ever changed (there is no throttle); and
`null-review-image` answers `image-too-old` in both tables. The first-failed-probe test passes on
both revisions (characterisation).

A throwaway worktree was used to check the suite can green: a scratch implementation of exactly
the fix above turned these 57 tests green (log
`.ignorelocal/evidence/0005-review-image-bump/pr112-throttle-green-simulation.log`; never
committed). It also showed the hung test earns its keep — `TimeoutError` subclasses `OSError`, so
`except OSError` listed before `except TimeoutError` returns `None` without killing the process
and the test fails on the unreaped pipe.

### §10 evidence schema (D5)

| Contract | Test | Observable |
|----------|------|------------|
| `1.23.0` is accepted and preserves bound findings | `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings[1.23.0]` | `recover_findings` returns the change-scoped findings for a bound packet |
| Older versions keep working | `::test_new_image_evidence_schema_preserves_bound_findings[1.19.0,1.21.0]` | unchanged, pass before and after |
| An unknown or missing version fails closed | `test_review_evidence.py::test_an_unknown_or_missing_evidence_schema_is_refused` (`1.24.0`, missing) | `ValueError("Unsupported or missing evidence schema")` |

## PR 112 follow-up round (red suite at `4ac5ff8`)

The two findings and the throttled probe they imply are pinned with **no expected-failure
marker**: the tests are plain red until the fix commits, so the implementation wave runs them as
ordinary tests.

Red run, `uv run pytest -q tests/test_worker.py tests/test_editor_state.py` at `4ac5ff8`:
**8 failed, 49 passed** in 33.5 s — every wait is bounded, nothing hangs. Log
`.ignorelocal/evidence/0005-review-image-bump/pr112-throttle-red.log`. The eight:

- `test_worker.py::test_the_review_image_probe_has_a_deadline_and_a_refresh_interval`
- `test_worker.py::test_a_hung_review_image_probe_does_not_stall_the_heartbeat`
- `test_worker.py::test_a_failed_review_image_probe_keeps_the_last_label[nonzero-exit]`
- `test_worker.py::test_a_failed_review_image_probe_keeps_the_last_label[oserror]`
- `test_worker.py::test_a_long_refresh_interval_keeps_one_probe_across_heartbeat_passes`
- `test_worker.py::test_a_changed_review_image_ref_is_inspected_at_once_and_a_failure_is_unknown`
- `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[null-review-image]`
- `test_editor_state.py::test_the_state_command_reports_the_same_label_driven_state[null-review-image]`

Characterisations in the same run, passing before and after: the heartbeat label test and
`test_a_first_failed_review_image_probe_reports_no_image`, plus the 22 `test_editor_state.py`
label cases (including `no-review-image` and `no-label`, still `image-too-old`). Static tier at
`4ac5ff8`: `ruff check .`, `ruff format --check .` and `pyright -p pyproject.toml` clean.

Reconciliation for this round is due when the fix lands: the same command must report the 8
passing unmarked and the two files green (57 tests). The outcome goes here.

## Reconciliation record (W2.R, W3.R, W4.R)

All expected-failure markers from W1 are gone; no test in this plan's scope is xfail, xpass,
skipped or todo. Only `tests/test_review_image_pin.py`, `tests/test_editor_state.py`,
`tests/test_worker.py` and `tests/test_review_startup.py` changed (the marker removals), plus
the now-unused `import pytest` in `test_review_image_pin.py`.

| Wave | Unmarked tests | Command | Outcome |
|------|----------------|---------|---------|
| W2.R | `test_review_image_pin.py::test_the_revision_is_one_value_in_the_four_places`, `::test_the_revision_is_not_the_previous_pin`, `::test_the_base_image_is_digest_pinned_to_the_verified_release`, `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings[1.23.0]` | `uv run pytest -q <four node ids>` | 4 passed |
| W2.R | the whole of W1.3 (`tests/test_review_startup.py`, `tests/test_review_evidence.py`) | `uv run pytest -q tests/test_review_startup.py tests/test_review_evidence.py` | 83 passed |
| W3.R | the whole of W1.1 (`tests/test_review_image_pin.py`), W1.2's state tables and the heartbeat | `uv run pytest -q tests/test_review_image_pin.py tests/test_editor_state.py tests/test_worker.py` | 55 passed |
| W3.R | `test_review_image_pin.py::test_both_dockerfile_builds_carry_the_editor_contract_label`, `::test_the_script_verifies_the_contract_after_the_build`, `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label` (all 8 params: `no-status-record,no-review-image,no-label,null-label,label-present,not-an-integer,float-string,float`), `::test_the_state_command_reports_the_same_label_driven_state` (same 8), `test_worker.py::test_the_heartbeat_reports_the_review_image_contract_label` | `uv run pytest -q tests/test_review_image_pin.py tests/test_editor_state.py tests/test_worker.py` | 55 passed |
| W4.R | full list from `AGENTS.md` § Commands | see below | **met** — all pass at `9b607fc` |

W2.R also verified from `.ignorelocal/evidence/0005-review-image-bump/w2-build2.log` that the
build ended `EXIT=0`, built `localci-review:1` from mergeCraft `f6599f88…`, and that all
fourteen `patches/test_*.py` files ran (`--network=none`) and printed 23 `PASS` lines, and that
`git diff e9bdbce -- patches/test_*.py` is only the D5 `1.21.0` → `1.23.0` literal in
`patches/test_review_config.py`.

W4.R command outcomes at `9b607fc` (re-run from the top after the
`fix(0005): keep the plan id out of product code` handoff): `uv run ruff check .` 0,
`uv run ruff format --check .` 0, `uv run pyright -p pyproject.toml` 0 (0 errors),
`node --check localci/static/app.js` 0, `node --test tests/*.mjs` 144 pass,
`uv run pytest -q tests/test_public_release.py` 13 pass, and `uv run pytest -q`
**2664 passed, 1 skipped, 0 failed**. The earlier W4.R run at `5578c5f` failed only
`tests/test_lane_sync.py::test_product_code_names_no_plan_ids` because the W3 docstring in
`localci/controller.py::read_review_image` named the plan; `9b607fc` removed that reference
without changing behaviour, and no test was weakened. Full run:
`.ignorelocal/evidence/0005-review-image-bump/w4r-full-pytest-final.log` (the superseded red
run is kept as `w4r-full-pytest.log`).

How to run a contract by hand: the URL-read contracts use
`uv run pytest -q tests/test_review_image_pin.py` (files only), the state contracts
`uv run pytest -q tests/test_editor_state.py tests/test_worker.py tests/test_doctor_editor.py`
(fake Docker at `asyncio.create_subprocess_exec`, no daemon), and the schema contracts
`uv run pytest -q tests/test_review_startup.py tests/test_review_evidence.py`.

## W1.4 baseline failures and characterisations

Baseline failures (observed on `e9bdbce`, each xfail as above): the five `test_review_image_pin`
contracts that name the new revision/digest/label, the `1.23.0` schema case, the twelve
label-driven state cases (API and `--state`), and the heartbeat label case. 19 xfailed in the
targeted W1 run. At W2.R/W3.R all 19 pass unmarked; W4.R's full run confirms the
characterisations below still pass, with no test amended.

Characterisations and guards that already pass and must keep passing, unedited:

- `tests/test_review_policy.py` — 123 tests across the four contract suites below.
- `tests/test_review_permissions.py`
- `tests/test_compaction_journal.py`
- `tests/test_review_loop_guard.py`
- `test_review_image_pin.py::test_the_cosign_lines_are_byte_equal_to_the_baseline`
- `test_review_image_pin.py::test_every_patch_test_is_copied_and_run_without_network`
- `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[no-status-record,label-present]`
- `test_editor_state.py::test_the_state_command_reports_the_same_label_driven_state[no-status-record,label-present]`
- `test_editor_state.py::test_the_review_image_label_never_overrides_the_meta_contract`
- `test_doctor_editor.py::test_the_image_too_old_row_names_the_rebuild_command`
- `test_review_evidence.py::test_an_unknown_or_missing_evidence_schema_is_refused`
- `test_public_release.py::test_public_deployment_defaults`, `::test_amd64_review_build_requires_verified_base`

The four review-behaviour suites were run on the base revision: 123 passed.

## Notes and assumptions (no new contract invented)

- **The worker stores the label as Docker prints it.** D7 says a value that is not an integer
  is treated as missing, which is only observable if the raw label (for example `"1"`,
  `"not-a-number"`) is kept in `review_image.editor_contract`. The heartbeat test pins `"1"`
  and `"2"` as strings.
- **"No status record" and "a record without the label" are different.** The dashboard must
  read the raw `worker_status` row (or its absence); `Controller.status()` synthesises a
  default record and would erase the distinction D7 requires. The API tests seed the real
  settings row and assert the two answers.
- **`test_public_release.py` had to be adjusted in W1.** Its two tests hard-coded the old
  revision/digest and assumed one `docker run`. No implementation wave may edit tests, so W1
  derives the revision from `scripts/build_review.sh` (whose exact value
  `test_review_image_pin.py` pins) and makes the fake Docker answer `--print-contract`.
  Both tests pass before W2 and stay valid through W3.
