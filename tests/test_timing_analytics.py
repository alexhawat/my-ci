import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.store import Store
from localci.timing_analytics import (
    build_timing_payload,
    collect_run_timings,
    parse_act_duration,
    percentile,
    regression_flags,
)


def pr(n=1):
    return {
        "number": n,
        "title": "Test",
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": "o/r"}},
        "base": {"sha": "b" * 40, "repo": {"full_name": "o/r"}},
        "user": {"login": "o"},
    }


def test_percentile_empty_single_and_multi_sample():
    assert percentile([], 50) is None
    assert percentile([4.0], 95) == 4.0
    samples = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    assert percentile(samples, 50) == 5.5
    assert percentile(samples, 95) == pytest.approx(9.55, abs=0.01)


def test_parse_act_duration_and_queue_from_steps(tmp_path):
    assert parse_act_duration("1m30s") == 90
    assert parse_act_duration("45s") == 45
    assert parse_act_duration("") is None
    assert parse_act_duration("0s") is None

    store = Store(tmp_path / "db.sqlite")
    created = time.time() - 3600
    rid = store.enqueue("o/r", pr(), {})
    store.execute(
        "UPDATE runs SET created=?, started=?, finished=? WHERE id=?",
        (created, created + 12, created + 120, rid),
    )
    steps = [
        {
            "name": ".github/workflows/ci.yml",
            "state": "success",
            "started": created + 20,
            "finished": created + 100,
        },
        {"name": "mergeCraft", "state": "skipped", "started": created + 20, "finished": created + 25},
    ]
    store.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps), rid))
    with store.connect() as db:
        row = dict(db.execute("SELECT id,repo,created,started,steps FROM runs WHERE id=?", (rid,)).fetchone())
        timings = collect_run_timings(row, db)
    queue = next(item for item in timings if item["level"] == "queue")
    workflow = next(item for item in timings if item["level"] == "workflow")
    assert queue["duration_seconds"] == 12
    assert workflow["duration_seconds"] == 80
    assert workflow["gating"] == 1


def test_regression_flags_slowdowns():
    current = {("workflow", "ci.yml", "", ""): [100.0, 110.0, 120.0]}
    previous = {("workflow", "ci.yml", "", ""): [40.0, 45.0, 50.0]}
    flags = regression_flags(current, previous)
    assert len(flags) == 1
    assert flags[0]["delta_seconds"] > 0
    assert flags[0]["current_p95_seconds"] > flags[0]["previous_p95_seconds"]

    stable = regression_flags(
        {("workflow", "ci.yml", "", ""): [10.0, 11.0]}, {("workflow", "ci.yml", "", ""): [10.0, 10.5]}
    )
    assert stable == []


def test_migration_backfill_and_api_repo_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    path = tmp_path / "localci.db"
    store = Store(path)
    created = time.time() - 86400
    rid = store.enqueue("o/other", pr(2), {})
    store.execute(
        "UPDATE runs SET created=?, started=?, finished=?, steps=? WHERE id=?",
        (
            created,
            created + 5,
            created + 50,
            json.dumps(
                [
                    {
                        "name": "ci.yml",
                        "state": "success",
                        "started": created + 6,
                        "finished": created + 40,
                    }
                ]
            ),
            rid,
        ),
    )
    store.finish(rid, "success", "ok")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 16
        assert db.execute("SELECT COUNT(*) FROM run_timings WHERE run_id=?", (rid,)).fetchone()[0] >= 2

    remigrated = Store(path)
    assert (
        remigrated.rows("SELECT duration_seconds FROM run_timings WHERE run_id=? AND level='queue'", (rid,))[
            0
        ]["duration_seconds"]
        == 5
    )

    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.discover(
        [
            {
                "full_name": "o/r",
                "private": True,
                "html_url": "https://github.com/o/r",
                "default_branch": "main",
            }
        ]
    )
    rid2 = controller.store.enqueue("o/r", pr(3), {})
    controller.store.finish(rid2, "success", "ok")

    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        all_timings = http.get("/api/analytics/timings", params={"days": 30}).json()
        filtered = http.get("/api/analytics/timings", params={"days": 30, "repo": "o/r"}).json()
        analytics = http.get("/api/analytics", params={"days": 30, "repo": "o/r"}).json()
    assert "timings" in analytics and analytics["repo"] == "o/r"
    assert all_timings["queue"]["samples"] >= filtered["queue"]["samples"]
    assert filtered["repo"] == "o/r"


def test_build_timing_payload_sorts_slowest_gating(tmp_path):
    store = Store(tmp_path / "x.sqlite")
    now = time.time()
    for index, duration in enumerate((30, 90, 120)):
        rid = store.enqueue("o/r", pr(index + 10), {})
        store.execute(
            "UPDATE runs SET created=?, started=?, finished=?, steps=? WHERE id=?",
            (
                now - 3600,
                now - 3590,
                now - 3500,
                json.dumps(
                    [
                        {
                            "name": f"wf-{index}.yml",
                            "state": "success",
                            "started": now - 3580,
                            "finished": now - 3580 + duration,
                        }
                    ]
                ),
                rid,
            ),
        )
        store.finish(rid, "success", "ok")
    with store.connect() as db:
        payload = build_timing_payload(db, days=7, now=now, repo=None)
    assert payload["slowest_gating"][0]["p95_seconds"] >= payload["slowest_gating"][-1]["p95_seconds"]


def finished_run(store, messages):
    rid = store.enqueue("o/r", pr(), {})
    now = time.time()
    store.execute("UPDATE runs SET state='running',started=? WHERE id=?", (now, rid))
    with store.connect() as db:
        db.executemany(
            "INSERT INTO run_events(run_id,timestamp,phase,job,level,message) VALUES(?,?,'ci.yml','CI/test','INFO',?)",
            [(rid, now + index, message) for index, message in enumerate(messages)],
        )
    store.finish(rid, "success", "done")
    return rid


def test_repeated_step_names_do_not_keep_a_run_from_finishing(tmp_path):
    store = Store(tmp_path / "localci.db")
    finished_run(store, ["✅  Success - Main Install [1.5s]", "✅  Success - Main Install [2.5s]"])
    assert store.rows("SELECT state FROM runs") == [{"state": "success"}]
    assert store.rows("SELECT step,duration_seconds FROM run_timings WHERE level='step'") == [
        {"step": "Install", "duration_seconds": 4.0}
    ]


def test_a_timing_failure_does_not_keep_a_run_from_finishing(tmp_path, monkeypatch):
    def broken(*_):
        raise ValueError("bad evidence")

    monkeypatch.setattr("localci.timing_analytics.collect_run_timings", broken)
    store = Store(tmp_path / "localci.db")
    finished_run(store, [])
    assert store.rows("SELECT state FROM runs") == [{"state": "success"}]
    assert store.rows("SELECT * FROM run_timings") == []


def test_timings_outlive_the_pruned_run(tmp_path):
    store = Store(tmp_path / "localci.db")
    finished_run(store, ["✅  Success - Main Test [3s]"])
    now = time.time()
    store.prune_history(now, now + 60)
    assert store.rows("SELECT * FROM runs") == []
    assert store.rows("SELECT * FROM run_timings WHERE level='step'")
    store.prune_history(now + 91 * 86400, now)
    assert store.rows("SELECT * FROM run_timings") == []


def test_regressions_need_both_a_real_delay_and_a_real_ratio():
    key = ("workflow", "ci.yml", "", "")
    assert regression_flags({key: [3610.0]}, {key: [3600.0]}) == []
    assert regression_flags({key: [0.2]}, {key: [0.1]}) == []
    assert regression_flags({key: [20.0]}, {key: [10.0]})


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("1h2m3.45s", 3723.45),
        ("2h0m0s", 7200),
        ("125.5ms", 0.1255),
        ("1s500ms", 1.5),
        ("16µs", 16e-6),
        ("16μs", 16e-6),
        ("16us", 16e-6),
        ("42ns", 42e-9),
    ],
)
def test_go_step_durations(text, seconds):
    assert parse_act_duration(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["0ms", "-3ms", "1m 2s", "1hbad", "1.2.3s", "1s extra", "5"])
def test_invalid_or_empty_step_durations(text):
    assert parse_act_duration(text) is None


def test_long_and_subsecond_act_steps_are_recorded(tmp_path):
    store = Store(tmp_path / "localci.db")
    finished_run(store, ["✅  Success - Main Build [1h1m1s]", "✅  Success - Main Upload [12.5ms]"])
    assert store.rows("SELECT step,duration_seconds FROM run_timings WHERE level='step' ORDER BY step") == [
        {"step": "Build", "duration_seconds": 3661.0},
        {"step": "Upload", "duration_seconds": 0.0125},
    ]


def test_queue_slowdown_appears_once(tmp_path):
    store = Store(tmp_path / "localci.db")
    now = time.time()
    for number, age, delay in [(1, 90000, 10), (2, 3600, 25)]:
        rid = store.enqueue("o/r", pr(number), {})
        created = now - age
        store.execute("UPDATE runs SET created=?, started=? WHERE id=?", (created, created + delay, rid))
        store.finish(rid, "success", "done")
    with store.connect() as db:
        payload = build_timing_payload(db, days=1, now=now, repo="o/r")
    assert payload["queue"]["samples"] == 1
    assert [(flag["level"], flag["delta_seconds"]) for flag in payload["regressions"]] == [("queue", 15)]
