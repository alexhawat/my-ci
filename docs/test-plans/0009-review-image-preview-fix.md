# Test plan — review image preview fix and draft notes

Historical results below describe the original build. For the current contract, see
[tests/test_review_startup.py](../../tests/test_review_startup.py) and run the [project checks](../../README.md#development).

**Plan:** 0009 · **Spec:** my-ci spec §9 (preview), §10 (image bump) · **Owner:** `test-creator`

This is the contract-to-test map for the W1 red suite. The tests read files and call the
reporting/evidence APIs without Docker, github.com or a provider key. Tests whose behaviour
a later wave adds carry a non-strict `@pytest.mark.xfail(..., strict=False)` tagged
`green after W2` or `green after W3`; those markers are removed by `W2.R` and `W3.R`.
No test starts Docker, contacts github.com or a provider, or reads `LOCALCI_TOKEN_FILE`.

Baseline: `main` @ `d65d5b0` (contains plan 0007 merge and PR #118). New pin from W0.2:
mergeCraft `31aec5973b3df406c752db91fe9b6403dff8478c`, published image
`ghcr.io/alexhawat/mergecraft@sha256:6528457f9322768c6599d4083bf7ac262e6631558de58f1d09aff6c00e3d3138`,
editor contract `2`, packet schema `1.24.0`. Previous pin:
`c10cf8d9456506c456cf133ae00310dcd8a8a5ff` /
`sha256:a85e127f53e44f11c467615ce13c1db4d90779d343e2d984ef20148e4563c5bc`.

## Where things are

| Path | What |
|------|------|
| `tests/test_review_image_pin.py` | extended: new revision and digest, previous pin as `OLD_REVISION`, Cosign block unchanged |
| `tests/test_review_startup.py` | extended: `1.24.0` is accepted and keeps bound findings |
| `tests/test_review_evidence.py` | adjusted: unknown schema case uses `1.25.0`; `1.24.0` is no longer the refused example |
| `tests/test_reporting.py` | extended: D4 draft notes for the primary report and the recovered packet |

## Contracts → tests

### §10 the pin, digest and Cosign block (D1, D2, D3)

Invocation: tests read `scripts/build_review.sh`, `Dockerfile.review`, `README.md` and
`patches/`; nothing is executed.

| Contract | Test | Observable |
|----------|------|------------|
| One 40-hex revision in `scripts/build_review.sh` (1), `Dockerfile.review` (2) and `README.md` (1) | `test_review_image_pin.py::test_the_revision_is_one_value_in_the_four_places` | every 40-hex value is `31aec597…` |
| The previous pin `c10cf8d9…` is gone from those files | `::test_the_revision_is_not_the_previous_pin` | `c10cf8d9…` absent from all three files |
| `Dockerfile.review` pins the verified new digest | `::test_the_base_image_is_digest_pinned_to_the_verified_release` | `ARG BASE_IMAGE=ghcr.io/alexhawat/mergecraft@sha256:6528457f…` and the digest pattern |
| Cosign image, identity, issuer and `--certificate-github-workflow-sha "$revision"` are unchanged | `::test_the_cosign_lines_are_byte_equal_to_the_baseline` | the four-line block exactly, one identity and one issuer occurrence (characterisation) |
| Both `Dockerfile.review` builds carry the contract label and the script checks it before/after | `::test_both_dockerfile_builds_carry_the_editor_contract_label`, `::test_the_script_verifies_the_contract_after_the_build` | unchanged checks (characterisation) |
| Every `patches/test_*.py` is copied and run with `--network=none` | `::test_every_patch_test_is_copied_and_run_without_network` | 14 files (characterisation) |
| `patches/test_live_budget.py` stays unedited | `::test_the_live_budget_patch_test_is_unchanged` | SHA-256 contract (characterisation) |

### §10 evidence schema acceptance (D4, W1.2)

| Contract | Test | Observable |
|----------|------|------------|
| `1.24.0` is accepted and keeps bound findings | `test_review_startup.py::test_evidence_schema_1_24_0_preserves_bound_findings` | `bound_packet` returns `schema_version == "1.24.0"` and `recover_findings` returns the two bound change-scoped entries (`draft`, `final`) |
| Older accepted versions keep working | `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings[1.19.0,1.21.0,1.23.0]` | `recover_findings` returns bound findings (characterisations) |
| An unknown or missing version still fails closed | `test_review_evidence.py::test_an_unknown_or_missing_evidence_schema_is_refused[unknown,missing]` (`1.25.0`, missing) | `ValueError("Unsupported or missing evidence schema")` |

### D4 draft notes reporting (W1.3)

Invocation: `localci.reporting.reports(run, root, store, secrets)` and
`comment_body(run, "review", report, url)` over an artifact directory; the review state is
`blocked` (early-stopped). A primary report is `mergecraft.json`; a recovered packet is
`mergecraft-evidence.json` bound by `mergecraft-runtime.json` digest and revision. Draft
notes use two distinct Critical rows whose text contains the tokens `DRALPHA9384` and
`DRBETA7382`; the analyzer finding is one Major row.

| Contract | Test | Observable |
|----------|------|------------|
| Primary report with one analyzer finding and two draft notes | `test_reporting.py::test_early_stopped_review_reports_draft_notes_as_one_count_only_diagnostic[primary]` | `finding_count == 1`, one finding (analyzer), exactly one diagnostic containing the D4 sentence and the count `2`, no draft text/path in report JSON or comment body |
| Recovered 1.24.0 packet with one analyzer finding and two draft notes | `::test_early_stopped_review_reports_draft_notes_as_one_count_only_diagnostic[evidence]` | `findings_source == "evidence"`, `finding_count == 1`, one draft diagnostic with count `2`, no draft text/path in report JSON or comment body |
| No `draft_notes`, empty list, or malformed value add no diagnostic (primary) | `::test_draft_notes_absent_empty_or_malformed_add_no_diagnostic_to_primary_report[absent,empty,string,object]` | no D4 diagnostic; finding count remains 1; malformed token never appears |
| Same for the recovered 1.24.0 packet | `::test_draft_notes_absent_empty_or_malformed_add_no_diagnostic_to_recovered_packet[absent,empty,string,object]` | `findings_source == "evidence"`, finding count 1, no D4 diagnostic; malformed token never appears |
| A finished review is unchanged | `::test_finished_review_is_unchanged_with_no_draft_diagnostic` | success state, primary source, one finding, no D4 diagnostic, finding still rendered |

## W1.4 baseline failures and characterisations

Red run with `uv run pytest -q --runxfail tests/test_review_image_pin.py
tests/test_review_startup.py tests/test_review_evidence.py tests/test_reporting.py`:
**10 failed, 132 passed**. The ten expected-failure tests:

- `test_review_image_pin.py::test_the_revision_is_one_value_in_the_four_places` (green after W2)
- `test_review_image_pin.py::test_the_revision_is_not_the_previous_pin` (green after W2)
- `test_review_image_pin.py::test_the_base_image_is_digest_pinned_to_the_verified_release` (green after W2)
- `test_review_startup.py::test_evidence_schema_1_24_0_preserves_bound_findings` (green after W3)
- `test_reporting.py::test_early_stopped_review_reports_draft_notes_as_one_count_only_diagnostic[primary]` (green after W3)
- `test_reporting.py::test_early_stopped_review_reports_draft_notes_as_one_count_only_diagnostic[evidence]` (green after W3)
- `test_reporting.py::test_draft_notes_absent_empty_or_malformed_add_no_diagnostic_to_recovered_packet[absent,empty,string,object]` (four params, green after W3)

Why they fail on the baseline: the three pin tests still read the old revision/digest; the
`1.24.0` tests fail with `Unsupported or missing evidence schema`; the presence tests see no
D4 diagnostic; the recovered no-draft tests fail schema acceptance before reaching the
"no diagnostic" assertion.

Characterisations that pass before and after (the 132 ordinary passes include these):

- `test_review_image_pin.py`: the Cosign block byte equality, both build label checks, the
  contract-before/after check, the removed review-pipeline patch check, the unchanged
  `test_live_budget.py` SHA-256, and the patch-test copy/network check.
- `test_review_startup.py::test_new_image_evidence_schema_preserves_bound_findings` for
  `1.19.0`, `1.21.0`, `1.23.0`.
- `test_review_evidence.py::test_an_unknown_or_missing_evidence_schema_is_refused` for
  `1.25.0` and missing.
- `test_reporting.py::test_draft_notes_absent_empty_or_malformed_add_no_diagnostic_to_primary_report`
  (all 4 params), `::test_finished_review_is_unchanged_with_no_draft_diagnostic`, and every
  pre-existing reporting/evidence test.

Ordinary run without `--runxfail` (log `w1-normal.txt`): **132 passed, 10 xfailed**;
`ruff check tests`, `ruff format --check tests` and `pyright -p pyproject.toml` are clean.
Baseline environment note from W0.1: the browser gate starts Chromium, 258 passed and two
pre-existing `lanes.spec.cjs:332` app-bar wrap assertions fail at 761 px on this machine; this
suite does not touch the browser tests.

## Reconciliation record

| Wave | Unmarked tests / check | Command | Outcome |
|------|------------------------|---------|---------|
| W2.R | W1.1 pin tests (3 markers removed from `tests/test_review_image_pin.py`) | `uv run pytest -q tests/test_review_image_pin.py` | 9 passed |
| W2.R | image build `wv0009-w2` (log `w2-build.txt`) | `REVIEW_IMAGE=wv0009-w2 bash scripts/build_review.sh` | exit 0; 23 PASS lines; contract label 2; revision `31aec597…` |
| W2.R | `git diff d65d5b0 -- patches/test_*.py` | file diff | only `1.23.0` → `1.24.0` in `patches/test_review_config.py` |
| W3.R | W1.2 + W1.3 markers removed from `tests/test_review_startup.py` and `tests/test_reporting.py` | `uv run pytest -q tests/test_review_startup.py tests/test_review_evidence.py tests/test_reporting.py` | 133 passed; no `green after W` markers remain |
