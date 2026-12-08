"""The audit table, its pruning and the last-load record (spec §2).

``localci.store`` gains ``editor_audit`` with its index at schema 13, the pruning
insert of ``localci.agent_tokens`` and the ``editor_load:<repo>`` setting.  Every
test here is red until W3.
"""

import json
import sqlite3
import time

import pytest

from localci.store import SCHEMA_VERSION, Store

pytestmark = pytest.mark.xfail(
    reason="green after W3: the editor_audit table and its accessors do not exist yet", strict=False
)

DAY = 24 * 60 * 60
SECRET = "synthetic-review-key"
AUDIT_SQL = "INSERT INTO editor_audit(at,actor,repo,action,changed,result) VALUES(?,?,?,?,?,?)"


def pull_request(head: str = "a" * 40, base: str = "b" * 40) -> dict:
    return {
        "number": 4,
        "title": "Maintenance",
        "state": "open",
        "draft": False,
        "head": {"sha": head, "ref": "feature", "repo": {"full_name": "owner/repo"}},
        "base": {"sha": base, "repo": {"full_name": "owner/repo"}},
        "user": {"login": "owner"},
    }


def repository(name: str = "owner/repo") -> dict:
    return {
        "full_name": name,
        "private": True,
        "html_url": f"https://github.com/{name}",
        "default_branch": "main",
    }


def table_names(path) -> set:
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def index_names(path) -> set:
    with sqlite3.connect(path) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def user_version(path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def changed_of(row) -> list:
    value = row["changed"]
    return json.loads(value) if isinstance(value, str) else list(value)


def test_schema_version_is_thirteen():
    assert SCHEMA_VERSION == 13


def test_a_fresh_database_has_the_audit_table_its_index_and_rows(tmp_path):
    path = tmp_path / "db"
    store = Store(path)
    assert user_version(path) == SCHEMA_VERSION
    assert "editor_audit" in table_names(path)
    assert "editor_audit_repo" in index_names(path)
    store.close()


def test_a_version_twelve_database_migrates_and_keeps_its_rows(tmp_path):
    path = tmp_path / "db"
    old = Store(path)
    old.discover([repository()])
    rid = old.enqueue("owner/repo", pull_request(), {"review": True})
    old.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=12")

    store = Store(path)
    assert user_version(path) == SCHEMA_VERSION == 13
    assert "editor_audit" in table_names(path)
    assert "editor_audit_repo" in index_names(path)
    assert store.rows("SELECT name FROM repos")[0]["name"] == "owner/repo"
    assert store.rows("SELECT id,state FROM runs WHERE id=?", (rid,))[0]["state"] == "queued"
    # The documented older-database path copies the file before migrating it.
    assert (tmp_path / "db.pre-v13.sqlite").exists()
    store.close()


def test_record_editor_audit_round_trips(tmp_path):
    store = Store(tmp_path / "db")
    store.record_editor_audit("owner@example.com", "owner/repo", "save-review", ["review"], "ok")
    rows = store.editor_audit("owner/repo")
    assert len(rows) == 1
    assert rows[0]["actor"] == "owner@example.com"
    assert rows[0]["repo"] == "owner/repo"
    assert rows[0]["action"] == "save-review"
    assert changed_of(rows[0]) == ["review"]
    assert rows[0]["result"] == "ok"
    assert rows[0]["at"] > time.time() - 60
    store.close()


def test_editor_audit_reads_one_repository_in_insert_order(tmp_path):
    store = Store(tmp_path / "db")
    store.record_editor_audit("owner@example.com", "owner/repo", "save-review", ["review"], "ok")
    store.record_editor_audit(
        "tailscale:owner@example.com", "owner/other", "set-key", ["OPENAI_API_KEY"], "ok"
    )
    store.record_editor_audit("owner@example.com", "owner/repo", "key-audit", [], "refused:invalid")
    rows = store.editor_audit("owner/repo")
    assert [row["action"] for row in rows] == ["save-review", "key-audit"]
    assert rows[1]["result"] == "refused:invalid"
    store.close()


def test_an_insert_prunes_rows_older_than_180_days(tmp_path):
    store = Store(tmp_path / "db")
    now = time.time()
    store.execute(AUDIT_SQL, (now - 181 * DAY, "owner@example.com", "owner/repo", "save-review", "[]", "ok"))
    store.execute(AUDIT_SQL, (now - 100 * DAY, "owner@example.com", "owner/repo", "save-review", "[]", "ok"))
    store.record_editor_audit("owner@example.com", "owner/repo", "save-review", ["review"], "ok")
    kept = [row["at"] for row in store.editor_audit("owner/repo")]
    assert len(kept) == 2
    assert all(at > now - 180 * DAY for at in kept)
    store.close()


def test_a_stored_pipeline_never_puts_a_value_or_a_model_in_changed(tmp_path):
    """A save names keys and derived reviewers; a credential value and a model stay out."""
    from localci.editor_model import changed_review_keys

    store = Store(tmp_path / "db")
    before = {"review": True, "review_pipeline": []}
    after = {
        "review": True,
        "review_pipeline": [
            [
                {
                    "label": "Primary",
                    "model": "acme/model-1",
                    "credential": SECRET,
                }
            ]
        ],
        "review_key_updates": {"OPENAI_API_KEY": SECRET},
    }
    changed = changed_review_keys(before, after)
    store.record_editor_audit("owner@example.com", "owner/repo", "save-review", changed, "ok")
    row = store.editor_audit("owner/repo")[0]
    stored = json.dumps(changed_of(row))
    assert SECRET not in stored
    assert "acme/model-1" not in stored
    assert "Primary" not in stored
    assert "review_pipeline" in changed_of(row)
    assert "reviewer" in changed_of(row)
    store.close()


def test_editor_load_round_trips_and_is_absent_before_a_load(tmp_path):
    store = Store(tmp_path / "db")
    assert store.editor_load("owner/repo") is None
    record = {
        "revision": "0123456789abcdef",
        "branch": "main",
        "commit": "c" * 40,
        "present": True,
        "blockers": ["Register provider nowhere in the trusted base mergeCraft configuration"],
    }
    store.record_editor_load("owner/repo", record)
    assert store.editor_load("owner/repo") == record
    assert store.editor_load("owner/other") is None
    store.close()


def test_editor_load_is_replaced_not_appended(tmp_path):
    store = Store(tmp_path / "db")
    store.record_editor_load(
        "owner/repo",
        {"revision": "0" * 16, "branch": "main", "commit": "c" * 40, "present": False, "blockers": []},
    )
    store.record_editor_load(
        "owner/repo",
        {"revision": "1" * 16, "branch": "main", "commit": "d" * 40, "present": True, "blockers": ["x"]},
    )
    assert store.editor_load("owner/repo")["revision"] == "1" * 16
    rows = store.rows("SELECT key,value FROM settings WHERE key LIKE 'editor_load:%'")
    assert [row["key"] for row in rows] == ["editor_load:owner/repo"]
    assert json.loads(rows[0]["value"])["commit"] == "d" * 40
    store.close()
