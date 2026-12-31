"""Capture of failure records: the signature, the sweep before the prune, lane excerpts."""

import asyncio
import base64
import json
import logging
import re
import time
import urllib.parse

import pytest

from localci.controller import Controller
from tests.failure_support import (
    DAY,
    ERROR,
    NOW,
    REPO,
    SECRET,
    add_attempt,
    add_run,
    has_tables,
    make_controller,
    memory,
    record,
    records,
    sha,
    step_events,
)
from tests.lane_fix_support import CI_VALUE, FAKE_TOKEN, REVIEW_VALUE

FAILING = step_events("test", "Unit tests", ["collected 3 items", ERROR, "1 failed, 2 passed in 1.20s"])


def notes(store) -> dict[str, str]:
    assert has_tables(store), "no capture markers"
    return {r["ref"]: r["note"] for r in store.rows("SELECT ref,note FROM failure_captured")}


# ---------------------------------------------------------------- normalizer


@pytest.mark.parametrize(
    ("line", "normalized"),
    [
        ("commit 3f9ac01b2 is bad", "commit <hex> is bad"),
        ("at 0x7F3a in main", "at <hex> in main"),
        ("job 0b51d3c4-9a7e-4f10-8b55-6a2f0c9d1e77 died", "job <uuid> died"),
        ("expected 3 rows, got 12.5", "expected <num> rows, got <num>"),
        ("pid 1234567 exited", "pid <num> exited"),
        ("2026-12-30T01:02:03.456Z boom", "<time> boom"),
        ("[2026-12-30 01:02:03,456] boom", "[<time>] boom"),
        ("at 01:02:03 boom", "at <time> boom"),
        ("failed in 12.31s", "failed in <duration>"),
        ("took 3 minutes", "took <duration>"),
        ("took 1m23s", "took <duration>"),
        ("open /tmp/pytest-of-ci/pytest-12/a.txt: denied", "open <tmp>: denied"),
        ("open /var/folders/x1/ab/T/a.txt", "open <tmp>"),
        ("open /home/runner/work/_temp/ab12.sh", "open <tmp>"),
        ('File "app.py", line 42, in main', 'file "app.py", line <n>, in main'),
        ("  Too \t many   spaces ", "too many spaces"),
        # Part of a name, not a volatile number.
        ("test_case_3 failed on py312", "test_case_3 failed on py312"),
    ],
)
def test_normalize_line_replaces_each_volatile_part(line, normalized):
    assert memory().normalize_line(line) == normalized


@pytest.mark.parametrize(
    "line",
    [
        "ValueError: bad",
        "java.lang.NullPointerException",
        "FAILED tests/test_a.py::test_b",
        "error: no such file",
        "assert 1 == 2",
        "thread 'main' panicked at src/main.rs",
        "fatal: not a git repository",
        "Process completed with exit code 2",
        "exitcode '1': failure",
    ],
)
def test_each_error_pattern_selects_an_anchor(line):
    text = "\n".join(["plain one", line, "plain two"])
    assert memory().anchor_lines(text) == [line]


def test_anchor_lines_fall_back_to_last_five():
    text = "\n".join(["one", "two", "", "three", "four", "  ", "five", "six", ""])
    assert memory().anchor_lines(text) == ["two", "three", "four", "five", "six"]


def test_anchor_lines_are_at_most_twelve_of_200_characters():
    anchors = memory().anchor_lines("\n".join(f"error: {n} " + "x" * 300 for n in range(20)))
    assert len(anchors) == 12
    assert {len(line) for line in anchors} == {200}
    assert anchors[0].startswith("error: 0 ")


# ---------------------------------------------------------------- signature


def test_signature_is_stable_across_volatile_parts():
    fm = memory()
    first, anchors = fm.failure_signature(
        "ci.yml / test / pytest",
        "2026-12-30T01:02:03Z ValueError: 3f9ac01b2 in /tmp/a1/x.txt after 1.2s\nline 12: error: 7",
    )
    second, _ = fm.failure_signature(
        "ci.yml / test / pytest",
        "2027-01-02T11:12:13Z ValueError: 99bc01d2e4 in /tmp/zz9/y.txt after 340ms\nline 9: error: 81",
    )
    assert first == second
    assert re.fullmatch(r"[0-9a-f]{16}", first)
    assert anchors == ["<time> valueerror: <hex> in <tmp> after <duration>", "line <n>: error: <num>"]


def test_signature_differs_for_another_step_or_error():
    fm = memory()
    signatures = {
        fm.failure_signature(scope, text)[0]
        for scope in ("ci.yml / test / pytest", "ci.yml / test / mypy")
        for text in ("ValueError: bad", "KeyError: bad")
    }
    assert len(signatures) == 4


# ---------------------------------------------------------------- run records


def test_failed_run_leaves_one_record_per_failing_step(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    events = [
        *step_events("build", "Compile", ["ok"], failed=False),
        *step_events("test", "Unit tests", ["noise", ERROR]),
        *step_events("lint", "Ruff", ["error: F401 unused import"]),
    ]
    add_run(c.store, "r1", events=events)
    assert fm.capture(c, NOW + 5) == 1
    found = records(c.store)
    assert [(r["workflow"], r["job"], r["step"]) for r in found] == [
        ("ci.yml", "test", "Unit tests"),
        ("ci.yml", "lint", "Ruff"),
    ]
    first = found[0]
    signature, anchors = fm.failure_signature("ci.yml / test / Unit tests", f"noise\n{ERROR}")
    assert first["signature"] == signature and first["anchors"] == "\n".join(anchors)
    assert {k: first[k] for k in ("repo", "source", "pr", "head", "run_id", "attempt_id")} == {
        "repo": REPO,
        "source": "run",
        "pr": 7,
        "head": sha("a"),
        "run_id": "r1",
        "attempt_id": "",
    }
    assert (first["signature_version"], first["scope"]) == (1, "ci.yml / test / Unit tests")
    assert first["excerpt"] == f"noise\n{ERROR}"
    assert (first["outcome"], first["occurrences"], first["same_repo"]) == ("unresolved", 1, 1)
    assert (first["created"], first["last_seen"], first["resolved"]) == (NOW, NOW, None)
    assert notes(c.store) == {"r1": ""}
    c.store.close()


def test_a_fork_run_is_not_marked_same_repository(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", events=FAILING, head_repo="someone-else/r")
    fm.capture(c, NOW)
    assert record(c.store)["same_repo"] == 0
    c.store.close()


@pytest.mark.parametrize("state", ["error", "failure"])
def test_setup_error_leaves_one_record_from_the_message(tmp_path, state):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state=state, message="Checkout: error (merge conflict in 3 files)")
    fm.capture(c, NOW)
    row = record(c.store)
    assert (row["workflow"], row["job"], row["step"], row["scope"]) == ("", "", "", "")
    assert row["excerpt"] == "Checkout: error (merge conflict in 3 files)"
    assert row["anchors"] == "checkout: error (merge conflict in <num> files)"
    c.store.close()


@pytest.mark.parametrize("state", ["cancelled", "blocked", "skipped", "success", "running"])
def test_cancelled_blocked_skipped_runs_leave_none(tmp_path, state):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", state=state, events=FAILING)
    fm.capture(c, NOW)
    assert records(c.store) == []
    c.store.close()


def encodings() -> list[str]:
    return [
        SECRET,
        base64.b64encode(SECRET.encode()).decode(),
        urllib.parse.quote(SECRET, safe=""),
    ]


@pytest.mark.parametrize("form", encodings(), ids=["plain", "base64", "url"])
@pytest.mark.parametrize("offset", [6, 15, 24])
def test_excerpt_is_redacted_before_it_is_cut(tmp_path, form, offset):
    fm = memory()
    c = make_controller(tmp_path, secrets={"DEPLOY": SECRET})
    # The 2 000-byte cut falls ``offset`` bytes before the end of the secret.
    rest = 2000 - offset
    after = ["y" * 899, "y" * (rest - 900 - 1)]
    add_run(c.store, "r1", events=step_events("test", "Unit tests", ["x" * 900, form, *after]))
    fm.capture(c, NOW)
    text = json.dumps(record(c.store))
    assert "y" * 800 in text
    assert not [n for n in range(len(form) - 5) if form[n : n + 6] in text]
    c.store.close()


def test_a_secret_in_a_step_name_or_the_message_is_redacted(tmp_path):
    fm = memory()
    c = make_controller(tmp_path, secrets={"DEPLOY": SECRET})
    add_run(c.store, "r1", events=step_events("test", f"Use {SECRET}", ["error: no"]))
    add_run(c.store, "r2", pr=8, state="error", message=f"setup error: {SECRET}")
    fm.capture(c, NOW)
    assert len(records(c.store)) == 2
    assert SECRET not in json.dumps(records(c.store))
    c.store.close()


def test_control_characters_are_stripped(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(
        c.store, "r1", events=step_events("test", "Unit tests", ["\x1b[31merror: red\x1b[0m \x07\x00end"])
    )
    fm.capture(c, NOW)
    row = record(c.store)
    assert row["anchors"] == "error: red end"
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f]", row["excerpt"] + row["scope"])
    c.store.close()


def test_bounds(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    events = []
    for n in range(25):
        output = [f"error: é{n} item {i} " + "é" * 400 for i in range(18)]
        events += step_events(f"job{n}" + "j" * 500, "s" * 500, output)
    add_run(c.store, "r1", events=events)
    fm.capture(c, NOW)
    found = records(c.store)
    assert len(found) == 20
    for row in found:
        assert 1900 < len(row["excerpt"].encode()) <= 2000
        lines = row["anchors"].split("\n")
        assert len(lines) == 12 and max(map(len, lines)) <= 200
        assert max(len(row[name]) for name in ("workflow", "job", "step")) <= 200
    c.store.close()


def test_retry_of_same_head_increments_occurrences(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", events=FAILING)
    add_run(c.store, "r2", attempt=2, finished=NOW + 100, events=FAILING)
    add_run(c.store, "r3", head=sha("c"), finished=NOW + 200, events=FAILING)
    fm.capture(c, NOW + 300)
    same, other = records(c.store)
    assert (same["occurrences"], same["created"], same["last_seen"], same["run_id"]) == (
        2,
        NOW,
        NOW + 100,
        "r2",
    )
    assert (other["head"], other["occurrences"], other["signature"]) == (sha("c"), 1, same["signature"])
    c.store.close()


# ---------------------------------------------------------------- the sweep


def test_record_survives_controller_prune(tmp_path, monkeypatch):
    fm = memory()
    now = NOW
    monkeypatch.setattr(time, "time", lambda: now)
    c = make_controller(tmp_path)
    add_run(c.store, "r1", events=FAILING)
    log = tmp_path / "logs" / "r1.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("raw")
    artifacts = tmp_path / "artifacts" / "r1"
    artifacts.mkdir(parents=True)
    fm.capture(c, now)
    now += 15 * DAY
    c.prune()
    assert not c.store.rows("SELECT id FROM runs") and not c.store.rows("SELECT id FROM run_events")
    assert not log.exists() and not artifacts.exists()
    assert record(c.store)["excerpt"].splitlines()[1] == ERROR
    c.store.close()


def monitor(c: Controller) -> list[str]:
    """One pass of the worker's monitor loop with GitHub stubbed out."""
    order: list[str] = []
    prune = c.prune

    async def poll():
        order.append("poll")

    async def statuses():
        raise asyncio.CancelledError

    def pruned():
        order.append("prune")
        prune()

    c.poll, c.prune, c.sync_dashboard_pr_statuses = poll, pruned, statuses
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(c.monitor())
    return order


def test_monitor_captures_an_expiring_run_before_it_is_pruned(tmp_path):
    memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", finished=time.time() - 15 * DAY, events=FAILING)
    assert monitor(c) == ["poll", "prune"]
    assert c.store.rows("SELECT id FROM runs") == []
    assert record(c.store)["run_id"] == "r1"
    c.store.close()


def test_capture_error_marks_source_and_prune_still_runs(tmp_path, monkeypatch, caplog):
    memory()
    c = make_controller(tmp_path)
    old = time.time() - 15 * DAY
    add_run(c.store, "bad", finished=old - 1, events=FAILING)
    add_run(c.store, "good", pr=8, finished=old, events=FAILING)
    reports = c.reports

    def unreadable(run):
        if run["id"] == "bad":
            raise ValueError("text from the run")
        return reports(run)

    monkeypatch.setattr(c, "reports", unreadable)
    with caplog.at_level(logging.INFO):
        assert monitor(c) == ["poll", "prune"]
    assert c.store.rows("SELECT id FROM runs") == []
    assert [r["run_id"] for r in records(c.store)] == ["good"]
    assert notes(c.store) == {"bad": "ValueError", "good": ""}
    warnings = [r for r in caplog.records if getattr(r, "event_tag", "") == "failure-memory"]
    assert len(warnings) == 1 and "bad" in warnings[0].getMessage()
    assert "text from the run" not in caplog.text and ERROR not in caplog.text
    c.store.close()


def test_a_failing_sweep_does_not_stop_the_prune(tmp_path, monkeypatch, caplog):
    fm = memory()
    c = make_controller(tmp_path)

    def broken(controller, now):
        raise RuntimeError("no sweep")

    monkeypatch.setattr(fm, "capture", broken)
    assert monitor(c) == ["poll", "prune"]
    assert [r.getMessage() for r in caplog.records if getattr(r, "event_tag", "") == "failure-memory"]
    assert c.poll_error == ""
    c.store.close()


def test_unreadable_credentials_store_nothing(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    c.store.execute("INSERT INTO secrets VALUES(?,'ci:DEPLOY','not-a-ciphertext')", (REPO,))
    add_run(c.store, "r1", events=FAILING)
    add_run(c.store, "r2", pr=8, state="error", message="setup")
    add_attempt(c.store, "a1")
    fm.capture(c, NOW)
    assert records(c.store) == []
    assert notes(c.store) == {"r1": "InvalidToken", "r2": "InvalidToken", "a1": "InvalidToken"}
    c.store.close()


def test_sweep_is_idempotent_across_restart(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_run(c.store, "r1", events=FAILING)
    add_attempt(c.store, "a1")
    assert fm.capture(c, NOW) == 2
    before = records(c.store)
    c.store.close()
    c = make_controller(tmp_path)
    assert fm.capture(c, NOW + 60) == 0
    assert records(c.store) == before and len(before) == 2
    c.store.close()


def test_a_pass_takes_the_fifty_oldest_sources(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    for n in range(40):
        add_run(c.store, f"r{n}", pr=100 + n, state="error", message="setup", finished=NOW + 2 * n)
        add_attempt(c.store, f"a{n}", number=200 + n, finished=NOW + 2 * n + 1)
    assert fm.capture(c, NOW) == 50
    assert set(notes(c.store)) == {f"{kind}{n}" for kind in "ra" for n in range(25)}
    assert fm.capture(c, NOW) == 30
    c.store.close()


def test_setting_zero_captures_nothing(tmp_path):
    fm = memory()
    c = make_controller(tmp_path, days=0)
    add_run(c.store, "r1", events=FAILING)
    assert fm.capture(c, NOW) == 0
    assert records(c.store) == [] and notes(c.store) == {}
    c.store.close()


# ---------------------------------------------------------------- lane records


def test_lane_attempt_leaves_record_with_class_and_checks(tmp_path):
    fm = memory()
    c = make_controller(tmp_path, secrets={"DEPLOY": SECRET})
    add_attempt(c.store, "a1", kind="update", klass="stale", checks=["unit", f"e2e {SECRET}"])
    add_attempt(c.store, "a2", number=10, finished=None, outcome="running")
    fm.capture(c, NOW + 5)
    row = record(c.store)
    assert {k: row[k] for k in ("source", "pr", "head", "attempt_id", "run_id", "klass", "same_repo")} == {
        "source": "lane",
        "pr": 9,
        "head": sha("a"),
        "attempt_id": "a1",
        "run_id": "",
        "klass": "stale",
        "same_repo": 1,
    }
    assert json.loads(row["checks"]) == ["e2e [redacted]", "unit"]
    assert row["scope"] == "stale: e2e [redacted], unit"
    assert (row["excerpt"], row["anchors"], row["last_seen"]) == ("", "", NOW)
    assert row["signature"] == fm.failure_signature(row["scope"], "")[0]
    c.store.close()


def test_repeated_attempts_on_one_head_are_one_record(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_attempt(c.store, "a1", outcome="error")
    add_attempt(c.store, "a2", outcome="error", finished=NOW + 60)
    fm.capture(c, NOW + 90)
    row = record(c.store)
    assert (row["occurrences"], row["attempt_id"], row["last_seen"]) == (2, "a2", NOW + 60)
    c.store.close()


def test_fix_evidence_attaches_excerpt_and_never_the_agent_log(tmp_path):
    fm = memory()
    from tests.test_lane_fix import Case

    case = Case(tmp_path, log="AGENT-LOG-MARKER\n", summary="SUMMARY-MARKER\n")
    log = "2026-12-30T01:02:03.4567890Z \x1b[31merror: unsorted imports\x1b[0m\n"
    case.github.logs[501] = f"{log}env {CI_VALUE} {REVIEW_VALUE} {FAKE_TOKEN}\n"
    case.github.diff = "diff --git DIFF-MARKER\n"
    case.run()
    row = record(case.store)
    attempt = case.attempt()
    assert (row["source"], row["attempt_id"], row["head"]) == ("lane", attempt["id"], case.sha)
    assert (row["klass"], json.loads(row["checks"]), row["scope"]) == ("own", ["lint"], "own: lint")
    assert row["excerpt"].startswith("2026-12-30T01:02:03.4567890Z error: unsorted imports\nenv [redacted]")
    assert row["anchors"] == "<time> error: unsorted imports"
    assert row["signature"] == fm.failure_signature("own: lint", row["excerpt"])[0]
    text = json.dumps(row)
    for marker in ("AGENT-LOG-MARKER", "SUMMARY-MARKER", "DIFF-MARKER", CI_VALUE, REVIEW_VALUE, FAKE_TOKEN):
        assert marker not in text
    # The finished attempt was recorded when its evidence was built: it is not counted twice.
    assert notes(case.store) == {attempt["id"]: ""}
    case.store.close()


def test_a_log_that_could_not_be_read_is_not_an_excerpt(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_attempt(c.store, "a1", finished=None, outcome="running")
    checks = [{"name": "lint", "log": note} for note in ("log no longer available", "no log: other app")]
    fm.attach_lane_excerpt(c.store, "a1", {"checks": checks}, secrets=[], now=NOW)
    row = record(c.store)
    assert (row["excerpt"], row["anchors"]) == ("", "")
    c.store.close()


def test_each_failing_job_has_its_share_of_the_lane_excerpt(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    add_attempt(c.store, "a1", finished=None, outcome="running", checks=["one", "two"])
    checks = [{"name": name, "log": "z" * 5000 + f"\nerror: {name}"} for name in ("one", "two")]
    fm.attach_lane_excerpt(c.store, "a1", {"checks": checks}, secrets=[], now=NOW)
    row = record(c.store)
    assert len(row["excerpt"].encode()) <= 2000
    assert row["anchors"].split("\n") == ["error: one", "error: two"]
    assert "error: one" in row["excerpt"] and row["excerpt"].endswith("error: two")
    c.store.close()


def test_a_failing_excerpt_never_stops_the_fix(tmp_path, monkeypatch):
    fm = memory()
    from tests.test_lane_fix import Case

    def broken(*args, **kwargs):
        raise RuntimeError("no excerpt")

    monkeypatch.setattr(fm, "attach_lane_excerpt", broken)
    case = Case(tmp_path)
    case.run()
    assert case.attempt()["outcome"] == "pushed"
    assert records(case.store) == []
    case.store.close()


def test_a_lane_engine_with_the_memory_off_attaches_nothing(tmp_path):
    memory()
    from tests.test_lane_fix import Case

    case = Case(tmp_path)
    case.engine.failure_memory = False
    case.run()
    assert case.attempt()["outcome"] == "pushed"
    assert records(case.store) == []
    case.store.close()


# ---------------------------------------------------------------- more than one sweep can read


def backlog(c: Controller, count: int = 60) -> list[str]:
    """Failed runs and lane attempts that all expired while no worker ran."""
    old = time.time() - 20 * DAY
    for n in range(count):
        add_run(c.store, f"r{n}", pr=100 + n, finished=old + n, events=FAILING)
        add_attempt(c.store, f"a{n}", number=1000 + n, finished=old + n, outcome="error")
    return sorted([*(f"r{n}" for n in range(count)), *(f"a{n}" for n in range(count))])


def sources(c: Controller) -> list[str]:
    return sorted(row["run_id"] or row["attempt_id"] for row in records(c.store))


def test_an_expired_backlog_is_recorded_before_it_is_pruned(tmp_path):
    memory()
    c = make_controller(tmp_path)
    expected = backlog(c)
    monitor(c)
    assert sources(c) == expected
    assert c.store.rows("SELECT id FROM runs UNION ALL SELECT id FROM lane_attempts") == []
    c.store.close()


def test_a_sweep_out_of_time_leaves_the_rest_for_the_next_pass(tmp_path, monkeypatch):
    fm = memory()
    monkeypatch.setattr(fm, "DRAIN_SECONDS", 0, raising=False)
    c = make_controller(tmp_path)
    expected = backlog(c)
    log = tmp_path / "logs" / "r59.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("raw")
    prune = c.prune
    monitor(c)
    # One batch was read, and only what was read is gone.
    assert len(sources(c)) == 50
    kept = c.store.rows("SELECT id FROM runs UNION ALL SELECT id FROM lane_attempts")
    assert sorted([*sources(c), *(row["id"] for row in kept)]) == expected
    assert log.exists() and c.store.rows("SELECT 1 FROM run_events WHERE run_id='r59'")
    for _ in range(2):
        c.prune = prune
        monitor(c)
    assert sources(c) == expected
    assert c.store.rows("SELECT id FROM runs UNION ALL SELECT id FROM lane_attempts") == []
    assert not log.exists()
    c.store.close()


def test_what_fixed_a_waiting_failure_waits_with_it(tmp_path, monkeypatch):
    fm = memory()
    monkeypatch.setattr(fm, "DRAIN_SECONDS", 0, raising=False)
    monkeypatch.setattr(fm, "SWEEP", 1)
    c = make_controller(tmp_path)
    old = time.time() - 20 * DAY
    add_run(c.store, "first", pr=6, finished=old, events=FAILING)
    add_run(c.store, "failed", pr=7, finished=old + 1, events=FAILING)
    add_run(c.store, "green", pr=7, head=sha("c"), state="success", finished=old + 2)
    add_run(c.store, "unrelated", pr=8, state="success", finished=old + 3)
    prune = c.prune
    monitor(c)
    assert [row["id"] for row in c.store.rows("SELECT id FROM runs ORDER BY id")] == ["failed", "green"]
    c.prune = prune
    monitor(c)
    assert record(c.store, run_id="failed")["fix_commit"] == sha("c")
    assert c.store.rows("SELECT id FROM runs") == []
    c.store.close()


def test_a_sweep_reads_one_batch_when_nothing_is_about_to_expire(tmp_path):
    fm = memory()
    c = make_controller(tmp_path)
    for n in range(60):
        add_run(c.store, f"r{n}", pr=100 + n, finished=time.time() - 60 + n / 10, events=FAILING)
    assert fm.capture(c, time.time()) == 50
    c.store.close()


def test_a_failed_sweep_holds_the_sources_for_a_day_only(tmp_path, monkeypatch):
    fm = memory()
    c = make_controller(tmp_path)
    backlog(c, 2)

    def broken(controller, now):
        raise RuntimeError("no sweep")

    monkeypatch.setattr(fm, "capture", broken)
    prune = c.prune
    monitor(c)
    assert len(c.store.rows("SELECT id FROM runs")) == 2
    now = time.time() + DAY + 60
    monkeypatch.setattr(time, "time", lambda: now)
    c.prune = prune
    monitor(c)
    assert c.store.rows("SELECT id FROM runs UNION ALL SELECT id FROM lane_attempts") == []
    c.store.close()


def test_with_the_memory_off_nothing_waits(tmp_path):
    memory()
    c = make_controller(tmp_path, days=0)
    backlog(c)
    monitor(c)
    assert records(c.store) == []
    assert c.store.rows("SELECT id FROM runs UNION ALL SELECT id FROM lane_attempts") == []
    c.store.close()
