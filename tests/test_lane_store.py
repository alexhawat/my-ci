"""Lane storage (spec §3): schema 11, lane settings, pass results and ``lane_prs`` accessors."""

import json
import sqlite3

import pytest
from pydantic import ValidationError

from localci.store import SCHEMA_VERSION, Store

REPO = "o/r"
LANE_TABLES = {
    "lane_prs": [
        "repo",
        "number",
        "lane",
        "kind",
        "state",
        "head",
        "base",
        "klass",
        "reason",
        "fix_attempts",
        "request",
        "title",
        "author",
        "created",
        "updated",
    ],
    "lane_attempts": [
        "id",
        "repo",
        "number",
        "lane",
        "kind",
        "head_before",
        "head_after",
        "klass",
        "checks",
        "summary",
        "outcome",
        "cost_usd",
        "started",
        "finished",
    ],
    "lane_promotions": [
        "id",
        "repo",
        "lane",
        "branch",
        "number",
        "head",
        "state",
        "included",
        "reason",
        "created",
        "finished",
        "paused",
    ],
}


def columns(path, table) -> list[str]:
    with sqlite3.connect(path) as db:
        return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


def primary_key(path, table) -> list[str]:
    with sqlite3.connect(path) as db:
        rows = sorted((row[5], row[1]) for row in db.execute(f"PRAGMA table_info({table})") if row[5])
    return [name for _, name in rows]


def user_version(path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_schema_supports_lanes():
    assert SCHEMA_VERSION >= 11


def test_a_fresh_database_has_the_lane_tables(tmp_path):
    path = tmp_path / "localci.db"
    Store(path)
    assert user_version(path) == SCHEMA_VERSION
    for table, expected in LANE_TABLES.items():
        assert columns(path, table) == expected, table
    assert primary_key(path, "lane_prs") == ["repo", "number"]
    assert primary_key(path, "lane_attempts") == ["id"]
    assert primary_key(path, "lane_promotions") == ["id"]
    with sqlite3.connect(path) as db:
        index = db.execute("PRAGMA index_info(lane_attempts_pr)").fetchall()
    assert [row[2] for row in index] == ["repo", "number", "started"]


def test_lane_column_defaults(tmp_path):
    path = tmp_path / "localci.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO lane_prs(repo,number,lane,state,created,updated) VALUES('o/r',1,'deps','waiting',1,1)"
        )
        db.execute(
            "INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,started) "
            "VALUES('a1','o/r',1,'deps','rerun','h',1)"
        )
        db.execute(
            "INSERT INTO lane_promotions(id,repo,lane,branch,head,state,created) "
            "VALUES('p1','o/r','deps','promote/x','h','open',1)"
        )
        db.row_factory = sqlite3.Row
        pr = dict(db.execute("SELECT * FROM lane_prs").fetchone())
        attempt = dict(db.execute("SELECT * FROM lane_attempts").fetchone())
        promotion = dict(db.execute("SELECT * FROM lane_promotions").fetchone())
    assert pr == {
        "repo": "o/r",
        "number": 1,
        "lane": "deps",
        "kind": "routed",
        "state": "waiting",
        "head": "",
        "base": "",
        "klass": "",
        "reason": "",
        "fix_attempts": 0,
        "request": "",
        "title": "",
        "author": "",
        "created": 1.0,
        "updated": 1.0,
    }
    assert attempt["head_after"] == "" and attempt["checks"] == "[]" and attempt["outcome"] == "running"
    assert attempt["cost_usd"] == 0 and attempt["finished"] is None
    assert promotion["included"] == "[]" and promotion["number"] is None and promotion["finished"] is None
    assert promotion["paused"] == 0


def test_a_promotions_table_without_paused_gains_it_with_rows_intact(tmp_path):
    """A database whose ``lane_promotions`` predates the ``paused`` marker, at the current
    schema version, gets the column on open; its rows read as not paused."""
    path = tmp_path / "localci.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE lane_promotions DROP COLUMN paused")
        db.execute(
            "INSERT INTO lane_promotions(id,repo,lane,branch,head,state,reason,created) "
            "VALUES('p1','o/r','deps','promote/x','h','merged','why',1)"
        )
    assert "paused" not in columns(path, "lane_promotions")
    store = Store(path)
    assert columns(path, "lane_promotions") == LANE_TABLES["lane_promotions"]
    (row,) = store.lane_promotions("o/r")
    assert (row["state"], row["reason"], row["paused"]) == ("merged", "why", 0)
    store.finish_lane_promotion("p1", "merged", "paused it", 2.0, paused=True)
    (row,) = store.lane_promotions("o/r")
    assert (row["reason"], row["paused"], row["finished"]) == ("paused it", 1, 2.0)


def make_version_10(path):
    """A database as the previous release left it: no lane tables, user_version 10."""
    store = Store(path)
    store.discover(
        [{"full_name": REPO, "private": True, "html_url": "https://github.com/o/r", "default_branch": "main"}]
    )
    store.execute(
        "UPDATE repos SET config=? WHERE name=?", (json.dumps({"watch_only": True, "custom": "kept"}), REPO)
    )
    store.save_auto_merge_settings({"interval_seconds": 90})
    with sqlite3.connect(path) as db:
        for table in LANE_TABLES:
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute("DROP INDEX IF EXISTS lane_attempts_pr")
        db.execute("PRAGMA user_version=10")
    store.close()


def test_a_version_10_database_upgrades_with_rows_intact(tmp_path):
    path = tmp_path / "localci.db"
    make_version_10(path)
    assert user_version(path) == 10
    migrated = Store(path)
    assert user_version(path) == SCHEMA_VERSION
    for table, expected in LANE_TABLES.items():
        assert columns(path, table) == expected, table
    (repo,) = migrated.rows("SELECT * FROM repos")
    assert repo["name"] == REPO and json.loads(repo["config"]) == {"watch_only": True, "custom": "kept"}
    assert migrated.auto_merge_settings() == {"interval_seconds": 90}
    # The one-time backup every upgrade takes, of the version-10 file.
    backup = path.with_suffix(".pre-v11.sqlite")
    assert backup.stat().st_mode & 0o777 == 0o600
    assert user_version(backup) == 10
    # Opening again is a no-op.
    Store(path)
    assert user_version(path) == SCHEMA_VERSION


def test_a_newer_database_is_still_refused(tmp_path):
    path = tmp_path / "localci.db"
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(RuntimeError) as caught:
        Store(path)
    assert str(caught.value) == "Database is newer than this my-ci release"


# ---------------------------------------------------------------- settings and results


def test_lane_settings_default_and_round_trip(tmp_path):
    store = Store(tmp_path / "localci.db")
    assert store.lane_settings() == {"interval_seconds": 60}
    store.save_lane_settings({"interval_seconds": 120})
    assert store.lane_settings() == {"interval_seconds": 120}
    # Separate from auto-merge's interval.
    assert store.auto_merge_settings() == {"interval_seconds": 60}
    rows = store.rows("SELECT value FROM settings WHERE key='lanes'")
    assert json.loads(rows[0]["value"]) == {"interval_seconds": 120}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (29, "Input should be greater than or equal to 30"),
        (0, "Input should be greater than or equal to 30"),
        (3601, "Input should be less than or equal to 3600"),
    ],
)
def test_lane_settings_refuse_out_of_range_values(tmp_path, value, message):
    store = Store(tmp_path / "localci.db")
    store.save_lane_settings({"interval_seconds": 45})
    with pytest.raises(ValidationError) as caught:
        store.save_lane_settings({"interval_seconds": value})
    (error,) = caught.value.errors()
    assert error["msg"] == message and error["loc"] == ("interval_seconds",)
    assert store.lane_settings() == {"interval_seconds": 45}


def test_lane_results_are_kept_per_repository(tmp_path):
    store = Store(tmp_path / "localci.db")
    assert store.lane_results() == {}
    value = {"checked": 1.0, "error": "", "permission": "", "lanes": {"deps": {"error": "", "counts": {}}}}
    store.record_lane_result(REPO, value)
    store.record_lane_result("o/other", {**value, "error": "x"})
    assert store.lane_results() == {REPO: value, "o/other": {**value, "error": "x"}}
    store.record_lane_result(REPO, {**value, "checked": 2.0})
    assert store.lane_results()[REPO]["checked"] == 2.0
    # Never mistaken for an auto-merge result, nor the other way round.
    assert store.auto_merge_results() == {}
    store.record_auto_merge_result(REPO, {"decisions": []})
    assert set(store.lane_results()) == {REPO, "o/other"}


# ---------------------------------------------------------------- lane_prs accessors


def test_upsert_lane_pr_inserts_then_updates_keeping_created_and_counters(tmp_path):
    store = Store(tmp_path / "localci.db")
    assert store.lane_prs(REPO) == []
    store.upsert_lane_pr(
        REPO,
        2,
        lane="deps",
        state="waiting",
        head="a" * 40,
        base="dep_test",
        title="Bump x",
        author="dependabot[bot]",
    )
    store.upsert_lane_pr(REPO, 1, lane="deps", state="waiting", base="dep_test")
    store.upsert_lane_pr("o/other", 1, lane="deps", state="waiting")
    rows = store.lane_prs(REPO)
    assert [row["number"] for row in rows] == [1, 2]
    second = rows[1]
    assert {k: second[k] for k in ("repo", "lane", "kind", "state", "head", "base", "title", "author")} == {
        "repo": REPO,
        "lane": "deps",
        "kind": "routed",
        "state": "waiting",
        "head": "a" * 40,
        "base": "dep_test",
        "title": "Bump x",
        "author": "dependabot[bot]",
    }
    assert second["fix_attempts"] == 0 and second["request"] == "" and second["created"] <= second["updated"]
    store.execute("UPDATE lane_prs SET fix_attempts=2,request='retry' WHERE repo=? AND number=2", (REPO,))
    store.upsert_lane_pr(
        REPO, 2, lane="deps", state="red", head="b" * 40, base="dep_test", reason="lint failure"
    )
    (updated,) = [row for row in store.lane_prs(REPO) if row["number"] == 2]
    assert updated["state"] == "red" and updated["head"] == "b" * 40 and updated["reason"] == "lint failure"
    assert updated["created"] == second["created"]
    assert updated["fix_attempts"] == 2 and updated["request"] == "retry"


def test_set_lane_pr_state(tmp_path):
    store = Store(tmp_path / "localci.db")
    store.upsert_lane_pr(REPO, 1, lane="deps", state="waiting")
    store.set_lane_pr_state(REPO, 1, "released", "no longer matches the lane")
    (row,) = store.lane_prs(REPO)
    assert row["state"] == "released" and row["reason"] == "no longer matches the lane"
    store.set_lane_pr_state(REPO, 1, "waiting")
    assert store.lane_prs(REPO)[0]["reason"] == ""
