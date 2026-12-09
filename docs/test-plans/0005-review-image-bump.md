# Test plan — the review image bump and the editor state it reports

**Plan:** 0005 · **Spec:** §10 (review image), §5.3 (state) · **Decisions:** D1, D5, D6, D7 ·
**Owner:** `test-creator`

This is the contract-to-test map for the W1 red suite. The suite was written before W2 and
W3 exist: it collects and lints clean, the files it reads are the real repository files, and
the tests that pin the new revision, digest, label and state machine fail on the base revision
as expected. Every test whose behaviour a later wave adds carries a non-strict
`@pytest.mark.xfail(..., strict=False)` tagged with the wave that greens it. No test starts
Docker, contacts github.com or a provider, or reads `LOCALCI_TOKEN_FILE`.

Baseline for this plan: `main` @ `e9bdbce`. New pin from W0.2: mergeCraft
`f6599f88c683b52a972cac5097d599e9c467c5a2`, published image
`ghcr.io/alexhawat/mergecraft@sha256:5593f475942f63aca1672eb552c55e56c3d25641594fb7cb38ca718966cbcdd5`,
editor contract `1`, packet schema `1.23.0`.

## Where things are

| Path | What |
|------|------|
| `tests/test_review_image_pin.py` | new: the revision in its four places, the base digest, the unchanged Cosign block, the contract label on both review builds, the offline patch tests |
| `tests/test_editor_state.py` | extended: the label-driven `image-too-old`/`not-running` split, read through the dashboard API and `--state` |
| `tests/test_worker.py` | extended: the heartbeat reports `review_image` and refreshes it when the image id changes |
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
A row without the label is `image-too-old` when the socket is absent; there being no row at all
is `not-running`; a label that is not a non-negative integer counts as missing; with a live
socket the label is irrelevant and `meta` decides `ready`/`contract-mismatch`.

| Contract | Test | Observable |
|----------|------|------------|
| Socket absent, no `review_image` / no label / null label | `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[no-review-image,no-label,null-label]` *(W3)* | `editor.state == "image-too-old"`, `contract is None` |
| Socket absent, label not an integer | `::test_a_missing_socket_uses_the_reported_review_image_label[not-an-integer,float-string,float]` *(W3)* | `image-too-old` |
| Socket absent, label present | `::test_a_missing_socket_uses_the_reported_review_image_label[label-present]` | `not-running` |
| No status record | `::test_a_missing_socket_uses_the_reported_review_image_label[no-status-record]` | `not-running` (the raw row is absent, not merely empty) |
| The label never overrides `meta` | `::test_the_review_image_label_never_overrides_the_meta_contract` (contract 1/7 × label `None`/`"1"`/`"not-a-number"`) | `ready`+1 or `contract-mismatch`+7 |
| `--state` reports the same label-driven state | `::test_the_state_command_reports_the_same_label_driven_state` (the same table) | one JSON line, the same state as the API |
| The heartbeat carries the label and re-reads it on a new image id | `test_worker.py::test_the_heartbeat_reports_the_review_image_contract_label` *(W3)* | `worker_status.review_image == {"id": …, "editor_contract": "1"}` then `"2"`, at least two faked `docker … inspect` calls |
| The doctor row for a stale image names the rebuild | `test_doctor_editor.py::test_the_image_too_old_row_names_the_rebuild_command` | `mergeCraft editor: image-too-old. Rebuild it with scripts/build_review.sh, then start the editor service` |

The Docker call in the heartbeat test is faked at `asyncio.create_subprocess_exec` (the house
seam `tests/test_runner_regressions.py` uses); the fake answers `docker … inspect` for the
common `--format`/`-f` templates. No Docker daemon is reached.

### §10 evidence schema (D5)

| Contract | Test | Observable |
|----------|------|------------|
| `1.23.0` is accepted and preserves bound findings | `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings[1.23.0]` *(W2)* | `recover_findings` returns the change-scoped findings for a bound packet |
| Older versions keep working | `::test_new_image_evidence_schema_preserves_bound_findings[1.19.0,1.21.0]` | unchanged, pass before and after |
| An unknown or missing version fails closed | `test_review_evidence.py::test_an_unknown_or_missing_evidence_schema_is_refused` (`1.24.0`, missing) | `ValueError("Unsupported or missing evidence schema")` |

## Expected-failure markers and the wave that clears each

| Marker reason | Tests | Greens at |
|---------------|-------|-----------|
| `green after W2: the revision moves to the mergeCraft commit with hosted mode` | `test_review_image_pin.py::test_the_revision_is_one_value_in_the_four_places` | W2 |
| `green after W2: the old pin is replaced everywhere` | `test_review_image_pin.py::test_the_revision_is_not_the_previous_pin` | W2 |
| `green after W2: the published image of the new revision is pinned by digest` | `test_review_image_pin.py::test_the_base_image_is_digest_pinned_to_the_verified_release` | W2 |
| `green after W2: PACKET_SCHEMA_VERSION 1.23.0 joins the accepted set` | `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings[1.23.0]` | W2 |
| `green after W3: the script labels both review builds with the contract` | `test_review_image_pin.py::test_both_dockerfile_builds_carry_the_editor_contract_label` | W3 |
| `green after W3: the script reads the label before and verifies it after the build` | `test_review_image_pin.py::test_the_script_verifies_the_contract_after_the_build` | W3 |
| `green after W3: editor_state reads the review image label from worker_status` | `test_editor_state.py::test_a_missing_socket_uses_the_reported_review_image_label[no-review-image,no-label,null-label,not-an-integer,float-string,float]`, `::test_the_state_command_reports_the_same_label_driven_state[same ids]` | W3 |
| `green after W3: the heartbeat reports the review image editor contract label` | `test_worker.py::test_the_heartbeat_reports_the_review_image_contract_label` | W3 |

`W2.R` removes the four W2 markers and runs those tests unmarked. `W3.R` removes the four W3
markers (including the per-parameter marks in `test_editor_state.py`). This plan splits W1.1
because the revision/digest half is W2's and the label half is W3's, even though the plan's
W2.R text names W1.1 as a whole; the W3 half cannot pass at W2 by construction.

## W1.4 baseline failures and characterisations

Baseline failures (observed on `e9bdbce`, each xfail as above): the five `test_review_image_pin`
contracts that name the new revision/digest/label, the `1.23.0` schema case, the twelve
label-driven state cases (API and `--state`), and the heartbeat label case. 19 xfailed in the
targeted W1 run.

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
