"""Storage of the failure memory: schema 17, the search index and retention.

Records are inserted directly, so these cases test the store alone.
"""

import asyncio
import sqlite3
import stat

import pytest
import yaml

from localci import store as store_module
from localci import worker
from localci.store import SCHEMA_VERSION, Store
from tests.failure_support import (
    DAY,
    NOW,
    REPO,
    add_attempt,
    add_record,
    add_run,
    has_tables,
    make_controller,
    memory,
    record,
    records,
    set_lane_pr,
    sha,
)

TABLES = {"failure_records", "review_summaries", "failure_captured"}
TRIGGERS = {"failure_records_fts_insert", "failure_records_fts_delete", "failure_records_fts_update"}


def names(path, kind: str) -> set[str]:
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type=?", (kind,))}


def version(path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def matches(store, query: str) -> list[int]:
    assert "failure_records_fts" in names(store.path, "table"), "no search index"
    return [
        row["rowid"]
        for row in store.rows(
            "SELECT rowid FROM failure_records_fts WHERE failure_records_fts MATCH ? ORDER BY rowid", (query,)
        )
    ]


def schema_16(path) -> None:
    """A populated database as the previous release left it."""
    store = Store(path)
    add_run(store, "old-run", finished=NOW)
    add_attempt(store, "old-attempt")
    store.close()
    with sqlite3.connect(path) as db:
        for trigger in TRIGGERS:
            db.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        for table in ("failure_records_fts", *TABLES):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute("PRAGMA user_version=16")


# ---------------------------------------------------------------- schema


def test_fresh_database_is_schema_17_with_tables(tmp_path):
    path = tmp_path / "localci.db"
    store = Store(path)
    assert version(path) == SCHEMA_VERSION == 17
    assert names(path, "table") >= TABLES | {"failure_records_fts"}
    assert names(path, "trigger") >= TRIGGERS
    assert names(path, "index") >= {
        "failure_records_signature",
        "failure_records_pr",
        "failure_records_created",
    }
    assert not store.rows("SELECT * FROM settings WHERE key='failure_memory_index'")
    store.close()


def test_upgrade_from_16_keeps_rows_and_writes_pre_v17_copy(tmp_path):
    path = tmp_path / "localci.db"
    schema_16(path)
    store = Store(path)
    assert version(path) == 17
    assert [r["id"] for r in store.rows("SELECT id FROM runs")] == ["old-run"]
    assert [r["id"] for r in store.rows("SELECT id FROM lane_attempts")] == ["old-attempt"]
    assert records(store) == []
    copy = tmp_path / "localci.pre-v17.sqlite"
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert version(copy) == 16
    assert not names(copy, "table") & TABLES
    store.close()


def test_fts_table_follows_inserts_updates_deletes(tmp_path):
    store = Store(tmp_path / "localci.db")
    first = add_record(store, signature="1" * 16, excerpt="frobnicate_widget exploded")
    second = add_record(store, signature="2" * 16, excerpt="unrelated text")
    assert matches(store, '"frobnicate_widget"') == [first]
    assert matches(store, '"widget"') == []  # "_" stays inside a token.
    store.execute("UPDATE failure_records SET fix_summary='pin the gizmo' WHERE id=?", (second,))
    assert matches(store, '"gizmo"') == [second]
    store.execute("UPDATE failure_records SET excerpt='quiet' WHERE id=?", (first,))
    assert matches(store, '"exploded"') == []
    store.execute("DELETE FROM failure_records WHERE id=?", (second,))
    assert matches(store, '"gizmo"') == []
    store.execute("INSERT INTO failure_records_fts(failure_records_fts) VALUES('integrity-check')")
    store.close()


def test_without_fts5_migration_succeeds_and_marks_index_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "localci.db"
    schema_16(path)
    monkeypatch.setattr(store_module, "has_fts5", lambda db: False, raising=False)
    store = Store(path)
    assert version(path) == 17
    assert store.rows("SELECT value FROM settings WHERE key='failure_memory_index'") == [
        {"value": "unavailable"}
    ]
    assert "failure_records_fts" not in names(path, "table")
    assert not names(path, "trigger") & TRIGGERS
    rid = add_record(store)
    store.execute("DELETE FROM failure_records WHERE id=?", (rid,))
    store.close()


def test_newer_database_is_still_refused(tmp_path):
    path = tmp_path / "localci.db"
    Store(path).close()
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError, match="Database is newer than this my-ci release"):
        Store(path)


# ---------------------------------------------------------------- retention


def summary(store, run: str, created: float):
    store.execute(
        "INSERT INTO review_summaries(run_id,repo,pr,head,created) VALUES(?,?,7,?,?)",
        (run, REPO, sha("a"), created),
    )


def test_prune_removes_records_older_than_setting(tmp_path):
    store = Store(tmp_path / "localci.db")
    edge = NOW - 60 * DAY
    # The age is that of the last occurrence, not the first.
    kept = add_record(store, signature="1" * 16, created=edge - 90 * DAY, last_seen=edge)
    add_record(store, signature="2" * 16, created=edge - 1, last_seen=edge - 1)
    summary(store, "kept", edge)
    summary(store, "gone", edge - 1)
    store.prune_history(NOW, NOW - 14 * DAY, 60)
    assert [r["id"] for r in records(store)] == [kept]
    assert [r["run_id"] for r in store.rows("SELECT run_id FROM review_summaries")] == ["kept"]
    assert store.rows("SELECT id FROM failure_records WHERE signature='2222222222222222'") == []
    store.close()


def test_retention_defaults_to_365_days(tmp_path):
    store = Store(tmp_path / "localci.db")
    kept = add_record(store, signature="1" * 16, last_seen=NOW - 365 * DAY)
    add_record(store, signature="2" * 16, last_seen=NOW - 365 * DAY - 1)
    store.prune_history(NOW, NOW - 14 * DAY)
    assert [r["id"] for r in records(store)] == [kept]
    store.close()


def test_setting_zero_removes_all(tmp_path):
    store = Store(tmp_path / "localci.db")
    add_record(store)
    summary(store, "r", NOW)
    store.execute("INSERT INTO failure_captured VALUES('run','r',?,'')", (NOW,))
    store.prune_history(NOW, NOW - 14 * DAY, 0)
    assert [store.rows(f"SELECT * FROM {table}") for table in sorted(TABLES)] == [[], [], []]
    store.close()


def test_markers_go_a_day_after_the_run_cutoff_once_their_source_is_gone(tmp_path):
    store = Store(tmp_path / "localci.db")
    assert has_tables(store), "no capture markers"
    # An old attempt a live pull request still refers to: without its marker the next
    # sweep would count the same failure again.
    add_attempt(store, "live", finished=NOW - 30 * DAY)
    store.execute("INSERT INTO prs VALUES(?,9,'{}')", (REPO,))
    limit = NOW - 15 * DAY
    for ref, at in (("live", limit - 1), ("gone", limit - 1), ("recent", limit)):
        store.execute("INSERT INTO failure_captured VALUES('attempt',?,?,'')", (ref, at))
    store.prune_history(NOW, NOW - 14 * DAY)
    assert [r["ref"] for r in store.rows("SELECT ref FROM failure_captured ORDER BY ref")] == [
        "live",
        "recent",
    ]
    store.close()


def test_row_limit_removes_oldest_unresolved_first(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "FAILURE_RECORD_LIMIT", 3, raising=False)
    store = Store(tmp_path / "localci.db")

    def add(n: int, outcome: str) -> int:
        return add_record(store, signature=f"{n:016x}", outcome=outcome, last_seen=NOW - 100 + n)

    resolved = [add(n, "resolved") for n in (1, 2)]
    unresolved = [add(n, "unresolved") for n in (3, 4, 5)]
    store.prune_history(NOW, NOW - 14 * DAY)
    assert [r["id"] for r in records(store)] == [*resolved, unresolved[-1]]
    store.execute("UPDATE failure_records SET outcome='resolved'")
    monkeypatch.setattr(store_module, "FAILURE_RECORD_LIMIT", 2)
    store.prune_history(NOW, NOW - 14 * DAY)
    assert [r["id"] for r in records(store)] == [resolved[1], unresolved[-1]]
    store.close()


def test_row_limit_applies_to_review_summaries(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "FAILURE_RECORD_LIMIT", 2, raising=False)
    store = Store(tmp_path / "localci.db")
    assert has_tables(store), "no review summaries"
    for n in range(4):
        summary(store, f"r{n}", NOW - 100 + n)
    store.prune_history(NOW, NOW - 14 * DAY)
    assert [r["run_id"] for r in store.rows("SELECT run_id FROM review_summaries ORDER BY created")] == [
        "r2",
        "r3",
    ]
    store.close()


def test_a_failing_memory_prune_does_not_stop_the_history_prune(tmp_path):
    store = Store(tmp_path / "localci.db")
    kept = add_record(store, last_seen=NOW - 400 * DAY)
    add_run(store, "expired", finished=NOW - 15 * DAY)
    store.execute("CREATE TRIGGER stop BEFORE DELETE ON failure_records BEGIN SELECT RAISE(FAIL,'stop'); END")
    expired, _ = store.prune_history(NOW, NOW - 14 * DAY)
    assert expired == ["expired"] and store.rows("SELECT id FROM runs") == []
    assert record(store)["id"] == kept
    store.close()


def test_purge_removes_one_repository_and_keeps_its_markers(tmp_path):
    store = Store(tmp_path / "localci.db")
    add_record(store)
    other = add_record(store, repo="o/other")
    summary(store, "r", NOW)
    store.execute("INSERT INTO failure_captured VALUES('run','r',?,'')", (NOW,))
    assert store.purge_failure_records(REPO) == 1
    assert [r["id"] for r in records(store)] == [other]
    assert store.rows("SELECT * FROM review_summaries") == []
    # A source still retained must not bring the deleted records back.
    assert [r["ref"] for r in store.rows("SELECT ref FROM failure_captured")] == ["r"]
    store.close()


def test_prune_of_runs_and_attempts_is_unchanged(tmp_path):
    """Characterisation: passes before and after the failure memory exists."""
    store = Store(tmp_path / "localci.db")
    cutoff = NOW - 14 * DAY
    for n, (state, finished) in enumerate(
        [("failure", cutoff - 1), ("success", cutoff - 1), ("error", cutoff), ("failure", NOW)]
    ):
        add_run(store, f"run{n}", state=state, finished=finished, attempt=n + 1, pr=20 + n)
    for n, finished in enumerate([cutoff - 1, cutoff, cutoff - 1, cutoff - 1, None]):
        add_attempt(store, f"attempt{n}", number=30 + n, finished=finished, outcome="error")
    set_lane_pr(store, 32, "red", sha("a"))
    set_lane_pr(store, 33, "merged", sha("a"))
    expired, finished = store.prune_history(NOW, cutoff)
    assert sorted(expired) == ["run0", "run1"]
    assert sorted(finished) == ["attempt0", "attempt1", "attempt2", "attempt3"]
    assert [r["id"] for r in store.rows("SELECT id FROM runs ORDER BY id")] == ["run2", "run3"]
    left = [r["id"] for r in store.rows("SELECT id FROM lane_attempts ORDER BY id")]
    assert left == ["attempt1", "attempt2", "attempt4"]
    store.close()


# ---------------------------------------------------------------- the setting


@pytest.mark.parametrize("value", ["", "abc", "-1", "29", "1096", "30.5", "3_65"])
def test_invalid_retention_setting_stops_worker_start(tmp_path, monkeypatch, value):
    monkeypatch.setenv("LOCALCI_FAILURE_MEMORY_DAYS", value)

    async def start():
        stop = asyncio.Event()
        stop.set()
        await worker.serve(tmp_path, stop)

    async def no_docker(*args, **kwargs):
        return 1, ""

    monkeypatch.setattr("localci.updater.docker", no_docker)
    with pytest.raises(ValueError, match="LOCALCI_FAILURE_MEMORY_DAYS"):
        asyncio.run(start())
    assert not (tmp_path / "localci.db").exists()


@pytest.mark.parametrize(("value", "left"), [("0", 0), ("365", 1)])
def test_a_worker_with_the_memory_off_deletes_the_records_when_it_starts(tmp_path, monkeypatch, value, left):
    """No reader finds a record then, also when GitHub cannot be read and nothing is pruned."""
    monkeypatch.setenv("LOCALCI_FAILURE_MEMORY_DAYS", value)
    store = Store(tmp_path / "localci.db")
    add_record(store)
    summary(store, "r", NOW)
    store.close()
    found = []

    async def monitor(self):
        found.extend(self.store.rows("SELECT id FROM failure_records"))
        found.extend(self.store.rows("SELECT run_id FROM review_summaries"))
        await asyncio.Event().wait()

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    async def start():
        stop = asyncio.Event()
        serving = asyncio.create_task(worker.serve(tmp_path, stop))
        await asyncio.sleep(0.3)
        stop.set()
        await serving

    monkeypatch.setattr(worker.Controller, "monitor", monitor)
    for name in ("worker", "index_legacy_logs"):
        monkeypatch.setattr(worker.Controller, name, idle)
    monkeypatch.setattr(worker.github_status, "monitor", idle)
    monkeypatch.setattr(worker.AutoMerger, "loop", idle)
    monkeypatch.setattr(worker.LaneEngine, "loop", idle)
    asyncio.run(start())
    assert len(found) == 2 * left


@pytest.mark.parametrize(("value", "days"), [(None, 365), ("0", 0), ("30", 30), ("1095", 1095)])
def test_valid_retention_settings(monkeypatch, value, days):
    monkeypatch.delenv("LOCALCI_FAILURE_MEMORY_DAYS", raising=False)
    if value is not None:
        monkeypatch.setenv("LOCALCI_FAILURE_MEMORY_DAYS", value)
    assert memory().retention_days() == days


def test_the_workers_setting_reaches_the_prune_and_the_dashboard(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localci.app import create_app

    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    c = make_controller(tmp_path, days=90)
    seen = []
    prune = c.store.prune_history
    monkeypatch.setattr(
        c.store, "prune_history", lambda *args, **hold: seen.append(args[2:]) or prune(*args, **hold)
    )
    c.prune()
    assert seen == [(90,)]

    async def no_image():
        return None

    monkeypatch.setattr(c, "refresh_review_image", no_image)
    with TestClient(create_app(tmp_path), headers={"Tailscale-User-Login": "owner@example.com"}) as client:
        # Not known until the worker has reported it.
        assert client.get("/api/state").json()["failure_memory_days"] is None
        asyncio.run(c.heartbeat({}))
        state = client.get("/api/state").json()
    assert (state["retention_days"], state["failure_memory_days"]) == (14, 90)
    c.store.close()


def test_compose_passes_the_setting_to_the_worker():
    from pathlib import Path

    services = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    value = services["worker"]["environment"].get("LOCALCI_FAILURE_MEMORY_DAYS")
    assert value == "${LOCALCI_FAILURE_MEMORY_DAYS:-365}"
