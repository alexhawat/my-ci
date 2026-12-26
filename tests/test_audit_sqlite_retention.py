import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from localci.controller import Controller
from localci.store import Store

DAY = 86400


def test_parallel_readers_and_two_writers(tmp_path):
    path = tmp_path / "store.db"
    s = Store(path)
    script = """
import sys
from pathlib import Path
from localci.store import Store
s = Store(Path(sys.argv[1]))
print("ready", flush=True)
input()
for i in range(100):
    s.append_events([(sys.argv[2],i,'ci','job','info','example')])
s.close()
"""
    writers = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(path), str(i)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        for i in range(2)
    ]

    def read():
        return [s.rows("SELECT count(*) AS n FROM run_events")[0]["n"] for _ in range(100)]

    try:
        for p in writers:
            assert p.stdout.readline().strip() == "ready"
        start = time.perf_counter()
        for p in writers:
            p.stdin.write("go\n")
            p.stdin.flush()
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(read) for _ in writers]
            for p in writers:
                assert p.wait(timeout=20) == 0
            for job in jobs:
                assert job.result() == sorted(job.result())
        print("200 reads + 200 commits", time.perf_counter() - start)
        assert s.rows("SELECT count(*) AS n FROM run_events") == [{"n": 200}]
    finally:
        for p in writers:
            if p.poll() is None:
                p.kill()
            p.wait()
        s.close()


def test_shared_writer_restart_and_busy(tmp_path):
    path = tmp_path / "store.db"
    s = Store(path)
    other = Store(path)
    with s.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert 0 < db.execute("PRAGMA busy_timeout").fetchone()[0] <= 30000
    s.close()
    with pytest.raises(sqlite3.ProgrammingError, match="Store closed"):
        s.rows("SELECT 1")
    with other.connect() as shared:
        assert shared is db
        shared.execute("PRAGMA busy_timeout=1")
    with sqlite3.connect(path) as external:
        external.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("INSERT INTO settings VALUES('test','1')")
    external.close()
    other.execute("INSERT INTO settings VALUES('test','1')")
    other.close()
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
    restarted = Store(path)
    assert restarted.rows("SELECT value FROM settings WHERE key='test'") == [{"value": "1"}]
    restarted.close()


def test_rollback_before_files(tmp_path):
    c = Controller(tmp_path)
    s = c.store
    s.execute("""INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,finished,snapshot,config)
        VALUES('r','o/r',1,'a','b',1,'failure',0,1,'{}','{}')""")
    s.append_events([("r", 1, "ci", "job", "info", "example")])
    log = tmp_path / "logs/r.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("example")
    s.execute("CREATE TRIGGER stop BEFORE DELETE ON runs BEGIN SELECT RAISE(ABORT,'stop'); END")
    with pytest.raises(sqlite3.IntegrityError, match="stop"):
        c.prune()
    assert s.rows("SELECT published FROM runs") == [{"published": 0}]
    assert s.rows("SELECT * FROM run_events") and log.exists()
    s.execute("DROP TRIGGER stop")
    c.prune()
    assert not s.rows("SELECT * FROM run_events") and not log.exists()
    s.close()


def test_history_and_live_references(tmp_path, monkeypatch):
    c = Controller(tmp_path)
    s = c.store
    now = 200 * DAY
    monkeypatch.setattr(time, "time", lambda: now)
    cutoff = now - 14 * DAY
    for i, finished in enumerate([cutoff - 1, cutoff, None, cutoff - 1]):
        s.execute(
            """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,outcome,started,finished)
            VALUES(?,'o/r',?,'lane','fix','a',?,'pushed',0,?)""",
            (str(i), i, "a" * 40, finished),
        )
        s.execute(
            """INSERT INTO lane_promotions(id,repo,number,lane,branch,head,state,created,finished)
            VALUES(?,'o/r',?,'lane','branch','a','closed',0,?)""",
            (str(i), i, finished),
        )
        s.execute("INSERT INTO revision_attempts(repo,pr,head,base,attempts) VALUES('o/r',?,'a','b',1)", (i,))
    s.execute(
        "INSERT INTO lane_prs(repo,number,lane,state,created,updated) VALUES('o/r',3,'lane','fixing',0,0)"
    )
    s.execute("INSERT INTO prs VALUES('o/r',1,'{}')")
    s.execute("UPDATE lane_promotions SET state='merged',included='[3]' WHERE id='3'")
    s.execute(
        "INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,snapshot,config) VALUES('live','o/r',2,'a','b',1,'running',0,'{}',?)",
        ('{"workflow_overrides":{"wf":{"version":2}}}',),
    )
    for version in range(1, 4):
        s.execute(
            "INSERT INTO workflow_versions VALUES('o/r','wf',?,'content','ref',0,?)", (version, version == 3)
        )
    c.prune()
    for table in ("lane_attempts", "lane_promotions"):
        assert {r["id"] for r in s.rows(f"SELECT id FROM {table}")} == {"1", "2", "3"}
    assert s.rows("SELECT key FROM settings WHERE key=?", ("agent_head:o/r:0:" + "a" * 40,))
    assert {r["version"] for r in s.rows("SELECT version FROM workflow_versions")} == {2, 3}
    now += 90 * DAY
    c.prune()
    assert len(s.rows("SELECT * FROM revision_attempts")) == 4
    now += 1
    c.prune()
    assert {r["pr"] for r in s.rows("SELECT pr FROM revision_attempts")} == {1, 2, 3}
    s.close()


def test_reclaim_after_prune_when_idle_with_disk_headroom(tmp_path, monkeypatch):
    from types import SimpleNamespace

    c = Controller(tmp_path)
    s = c.store
    s.execute("INSERT INTO workflow_versions VALUES('o/r','wf',1,zeroblob(2097152),'ref',0,0)")
    s.execute("INSERT INTO workflow_versions VALUES('o/r','wf',2,'content','ref',1,1)")
    s.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = s.path.stat().st_size
    saved = tmp_path / "saved.db"
    s.backup(saved)
    monkeypatch.setattr("localci.store.shutil.disk_usage", lambda path: SimpleNamespace(free=0))
    c.prune()
    assert s.path.stat().st_size == before
    monkeypatch.setattr("localci.store.shutil.disk_usage", lambda path: SimpleNamespace(free=1 << 30))
    s.execute("""INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,snapshot,config)
        VALUES('r','o/r',1,'a','b',1,'queued',0,'{}','{}')""")
    c.next_reclaim = 0
    c.prune()
    assert s.path.stat().st_size == before
    s.execute("DELETE FROM runs")
    c.next_reclaim = 0
    c.prune()
    assert s.path.stat().st_size < before
    assert s.rows("PRAGMA integrity_check") == [{"integrity_check": "ok"}]
    s.close()
    restored = Store(saved)
    assert restored.rows("SELECT count(*) AS n FROM workflow_versions") == [{"n": 2}]
    restored.close()


def test_writer_survives_peer_collection_and_thread_handoff(tmp_path):
    import gc

    path = tmp_path / "db"
    s = Store(path)
    peer = Store(path)
    cycle = [peer]
    cycle.append(cycle)
    with s.connect() as db:
        db.execute("INSERT INTO settings VALUES('test',0)")
        del peer, cycle
        gc.collect()
        assert db.in_transaction
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: s.execute("UPDATE settings SET value=value+1 WHERE key='test'"), range(100)))
    assert s.rows("SELECT value FROM settings WHERE key='test'") == [{"value": "100"}]
    s.close()
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")


def test_revision_grace_resets_on_reappearance_across_restart(tmp_path, monkeypatch):
    c = Controller(tmp_path)
    now = 200 * DAY
    monkeypatch.setattr(time, "time", lambda: now)
    c.store.execute("INSERT INTO revision_attempts(repo,pr,head,base,attempts) VALUES('o/r',7,'a','b',3)")
    c.prune()
    now += 89 * DAY
    c.store.replace_prs("o/r", [{"number": 7}])
    c.store.replace_prs("o/r", [])
    c.store.close()
    c = Controller(tmp_path)
    now += 2 * DAY
    c.prune()
    assert c.store.rows("SELECT attempts FROM revision_attempts") == [{"attempts": 3}]
    c.store.close()


def test_short_write_completes_during_continuous_log_commits(tmp_path):
    path = tmp_path / "store.db"
    s = Store(path)
    script = """
import sys
from pathlib import Path
from localci.store import Store
s = Store(Path(sys.argv[1]))
for i in range(500000):
    s.append_events([("busy",i,"ci","job","info","sample")])
    if i == 10:
        print("writing", flush=True)
    if i % 20 == 0 and s.rows("SELECT key FROM settings WHERE key='short'"):
        break
else:
    raise RuntimeError("no concurrent write observed")
s.close()
"""
    writer = subprocess.Popen([sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert writer.stdout.readline().strip() == "writing"
        s.execute("INSERT INTO settings VALUES('short','1')")
        assert writer.wait(timeout=15) == 0
    finally:
        if writer.poll() is None:
            writer.kill()
        writer.wait()
        s.close()


def test_only_telemetry_uses_normal_and_restores_full_after_rollback(tmp_path):
    s = Store(tmp_path / "store.db")
    with pytest.raises(ValueError):
        with s._telemetry() as db:
            assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
            db.execute("INSERT INTO settings VALUES('rollback','1')")
            raise ValueError
    with s.connect() as db:
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert not db.execute("SELECT key FROM settings WHERE key='rollback'").fetchall()
    s.close()


def test_inactive_workflow_history_ignores_missing_version_and_keeps_boundary(tmp_path):
    s = Store(tmp_path / "store.db")
    now = 200 * DAY
    s.execute(
        "INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,snapshot,config) VALUES('live','o/r',2,'a','b',1,'running',0,'{}',?)",
        ('{"workflow_overrides":{"wf":{}}}',),
    )
    for version, age in enumerate((91, 90, 89, 120), 1):
        s.execute(
            "INSERT INTO workflow_versions VALUES('o/r','wf',?,'content','ref',?,0)",
            (version, now - age * DAY),
        )
    s.prune_history(now, now - 14 * DAY)
    assert {r["version"] for r in s.rows("SELECT version FROM workflow_versions")} == {2, 3, 4}
    s.close()
