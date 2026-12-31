"""The review summary kept for a run: verdict, counts and fingerprints, never finding text."""

import json
import time

import pytest

from tests.failure_support import (
    DAY,
    NOW,
    REPO,
    add_run,
    has_tables,
    make_controller,
    memory,
    sha,
    write_review,
)


def finding(severity="Major", fingerprint="f" * 64, **fields) -> dict:
    return {
        "severity": severity,
        "message": "MESSAGE-MARKER",
        "path": "src/PATH-MARKER.py",
        "evidence": ["EVIDENCE-MARKER"],
        "remediation": "REMEDY-MARKER",
        "fingerprint": fingerprint,
        **fields,
    }


def summaries(store) -> list[dict]:
    assert has_tables(store), "no review summaries"
    return store.rows("SELECT * FROM review_summaries ORDER BY run_id")


def note(store) -> str:
    [row] = store.rows("SELECT note FROM failure_captured")
    return row["note"]


@pytest.fixture
def case(tmp_path):
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state="success", message="passed", review={"state": "success"})
    c.sweep = lambda: memory().capture(c, NOW)
    yield c
    c.store.close()


def test_summary_from_primary_report(case, tmp_path):
    findings = [finding(), finding("major", "e" * 64), finding("Trivial", "d" * 64), finding("odd", "c" * 64)]
    write_review(tmp_path, "r1", findings, verdict="approve")
    case.sweep()
    [row] = summaries(case.store)
    assert {k: row[k] for k in ("run_id", "repo", "pr", "head", "verdict", "finding_count", "created")} == {
        "run_id": "r1",
        "repo": REPO,
        "pr": 7,
        "head": sha("a"),
        "verdict": "approve",
        "finding_count": 4,
        "created": NOW,
    }
    assert json.loads(row["severities"]) == {"major": 2, "trivial": 1, "unknown": 1}
    assert json.loads(row["fingerprints"]) == ["f" * 64, "e" * 64, "d" * 64, "c" * 64]
    assert note(case.store) == ""


def test_a_failed_review_run_keeps_its_summary_too(case, tmp_path):
    case.store.execute("DELETE FROM runs")
    add_run(case.store, "r2", state="failure", review={"state": "failure"}, message="mergeCraft: failure")
    write_review(tmp_path, "r2", [finding()])
    case.sweep()
    assert [(r["run_id"], r["verdict"]) for r in summaries(case.store)] == [("r2", "request_changes")]


def test_a_report_without_an_evidence_packet_has_no_verdict(case, tmp_path):
    write_review(tmp_path, "r1", [], verdict=None)
    case.sweep()
    [row] = summaries(case.store)
    assert (row["verdict"], row["finding_count"], row["severities"]) == ("", 0, "{}")


def test_at_most_100_fingerprints(case, tmp_path):
    write_review(tmp_path, "r1", [finding(fingerprint=f"{n:064x}") for n in range(130)])
    case.sweep()
    [row] = summaries(case.store)
    assert row["finding_count"] == 130
    assert json.loads(row["fingerprints"]) == [f"{n:064x}" for n in range(100)]


def test_no_finding_text_is_stored(case, tmp_path):
    findings = [
        finding(severity="SEVERITY MARKER"),
        finding(fingerprint="a sentence with FINGERPRINT-MARKER inside"),
        finding(fingerprint=17),
        finding(fingerprint=None),
    ]
    write_review(tmp_path, "r1", findings, verdict="VERDICT-MARKER with prose")
    case.sweep()
    [row] = summaries(case.store)
    assert "MARKER" not in json.dumps(row)
    assert row["finding_count"] == 4
    assert json.loads(row["fingerprints"]) == ["f" * 64]


@pytest.mark.parametrize("report", ["missing", "oversized", "invalid"])
def test_missing_or_oversized_report_stores_nothing_and_marks_source(case, tmp_path, report):
    if report != "missing":
        path = write_review(tmp_path, "r1", [finding()]) / "mergecraft.json"
        path.write_text(" " * 2_000_001 if report == "oversized" else "{not json")
    case.sweep()
    assert summaries(case.store) == []
    assert note(case.store).startswith("review: ")
    assert case.sweep() == 0


def test_a_missing_report_does_not_lose_the_failure_record(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state="error", message="setup", review={"state": "error"})
    fm.capture(c, NOW)
    assert len(c.store.rows("SELECT id FROM failure_records")) == 1
    assert note(c.store).startswith("review: ")
    c.store.close()


@pytest.mark.parametrize(
    "review",
    [
        {"state": "skipped"},
        {"state": "error", "never_started": True},
        # No credential, or a configuration that cannot run: the runner ends the step here.
        {"state": "blocked"},
    ],
)
def test_a_review_that_never_ran_is_not_a_capture_error(tmp_path, review):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state="success", review=review)
    assert fm.capture(c, NOW) == 1
    assert summaries(c.store) == [] and note(c.store) == ""
    c.store.close()


def test_a_blocked_review_that_ran_keeps_its_summary(tmp_path):
    """An inconclusive review is blocked too, and can have reported findings."""
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state="blocked", review={"state": "blocked"})
    directory = write_review(tmp_path, "r1", [finding()])
    (directory / "mergecraft-runtime.json").write_text("{}")
    fm.capture(c, NOW)
    assert [row["finding_count"] for row in summaries(c.store)] == [1] and note(c.store) == ""
    c.store.close()


def test_a_blocked_review_that_ran_without_a_report_is_noted(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state="blocked", review={"state": "blocked"})
    directory = tmp_path / "artifacts" / "r1"
    directory.mkdir(parents=True)
    (directory / "mergecraft-runtime.json").write_text("{}")
    fm.capture(c, NOW)
    assert summaries(c.store) == [] and note(c.store).startswith("review: ")
    c.store.close()


def test_summary_survives_prune(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    finished = time.time() - 15 * DAY
    add_run(c.store, "r1", state="success", review={"state": "success"}, finished=finished)
    directory = write_review(tmp_path, "r1", [finding()])
    fm.capture(c, time.time())
    c.prune()
    assert not directory.exists() and not c.store.rows("SELECT id FROM runs")
    assert [r["run_id"] for r in summaries(c.store)] == ["r1"]
    c.store.close()
