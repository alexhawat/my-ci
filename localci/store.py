import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from localci.lanes import LaneSettings, repo_lanes
from localci.results import aggregate

log = logging.getLogger(__name__)
ACTIVE = ("queued", "running")
# Why a run ended, when the system rather than its checks decided. Only these
# system-caused endings are re-queued automatically; an operator's cancel is final.
NESTED_DOCKER_FAULT = "nested_docker_fault"
RECOVERABLE = ("pr_inactive", "repo_disabled", "worker_interrupted", NESTED_DOCKER_FAULT)
MAX_RECOVERIES = 3  # Unbilled automatic re-runs per PR revision; bounds crash loops.
SCHEMA_VERSION = 17
# Failure records and review summaries outlive their runs. The age is the worker's
# LOCALCI_FAILURE_MEMORY_DAYS; the row limit of each table is fixed.
FAILURE_MEMORY_DAYS = 365
# A finished run and lane attempt, with its events, log and artifacts, goes at this age.
HISTORY_SECONDS = 14 * 86400
FAILURE_RECORD_LIMIT = 20_000
WORKFLOW_HISTORY_SECONDS = 90 * 86400
# The mergeCraft editor's audit rows are pruned on insert; the worker's prune pass
# never runs in the dashboard process that writes them.
EDITOR_AUDIT_RETENTION_DAYS = 180
PR_PAUSED = "pr_paused"
PR_PAUSED_MESSAGE = "Pull request paused by operator"
DASHBOARD_LATEST_RUNS = """SELECT r.* FROM runs r JOIN (
    SELECT id, ROW_NUMBER() OVER (
        PARTITION BY repo,pr ORDER BY created DESC,rowid DESC
    ) AS position FROM runs
) ranked ON ranked.id=r.id WHERE ranked.position=1
ORDER BY r.created DESC,r.rowid DESC LIMIT 100"""
FAILURE_MEMORY_SCHEMA = """
    CREATE TABLE IF NOT EXISTS failure_records (
        id INTEGER PRIMARY KEY,
        repo TEXT NOT NULL, source TEXT NOT NULL,
        pr INTEGER NOT NULL, head TEXT NOT NULL,
        run_id TEXT NOT NULL DEFAULT '', attempt_id TEXT NOT NULL DEFAULT '',
        workflow TEXT NOT NULL DEFAULT '', job TEXT NOT NULL DEFAULT '', step TEXT NOT NULL DEFAULT '',
        klass TEXT NOT NULL DEFAULT '', checks TEXT NOT NULL DEFAULT '[]',
        signature TEXT NOT NULL, signature_version INTEGER NOT NULL,
        scope TEXT NOT NULL DEFAULT '', anchors TEXT NOT NULL DEFAULT '', excerpt TEXT NOT NULL DEFAULT '',
        same_repo INTEGER NOT NULL DEFAULT 0,
        outcome TEXT NOT NULL DEFAULT 'unresolved',
        fix_kind TEXT NOT NULL DEFAULT '', fix_ref TEXT NOT NULL DEFAULT '',
        fix_commit TEXT NOT NULL DEFAULT '', fix_summary TEXT NOT NULL DEFAULT '',
        occurrences INTEGER NOT NULL DEFAULT 1,
        created REAL NOT NULL, last_seen REAL NOT NULL, resolved REAL,
        UNIQUE(repo, source, pr, head, signature)
    );
    CREATE INDEX IF NOT EXISTS failure_records_signature ON failure_records(repo, signature);
    CREATE INDEX IF NOT EXISTS failure_records_pr ON failure_records(repo, pr);
    CREATE INDEX IF NOT EXISTS failure_records_created ON failure_records(created);
    CREATE TABLE IF NOT EXISTS review_summaries (
        run_id TEXT PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL,
        verdict TEXT NOT NULL DEFAULT '', finding_count INTEGER NOT NULL DEFAULT 0,
        severities TEXT NOT NULL DEFAULT '{}', fingerprints TEXT NOT NULL DEFAULT '[]',
        created REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS failure_captured (
        kind TEXT NOT NULL, ref TEXT NOT NULL, at REAL NOT NULL, note TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (kind, ref)
    );
"""
# One statement each: a trigger body holds semicolons, so ``_schema`` cannot split them.
FAILURE_INDEX_SCHEMA = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS failure_records_fts USING fts5(
        scope, anchors, excerpt, fix_summary,
        content='failure_records', content_rowid='id',
        tokenize="unicode61 remove_diacritics 2 tokenchars '_'"
    )""",
    """CREATE TRIGGER IF NOT EXISTS failure_records_fts_insert AFTER INSERT ON failure_records BEGIN
        INSERT INTO failure_records_fts(rowid,scope,anchors,excerpt,fix_summary)
        VALUES(new.id,new.scope,new.anchors,new.excerpt,new.fix_summary);
    END""",
    """CREATE TRIGGER IF NOT EXISTS failure_records_fts_delete AFTER DELETE ON failure_records BEGIN
        INSERT INTO failure_records_fts(failure_records_fts,rowid,scope,anchors,excerpt,fix_summary)
        VALUES('delete',old.id,old.scope,old.anchors,old.excerpt,old.fix_summary);
    END""",
    """CREATE TRIGGER IF NOT EXISTS failure_records_fts_update
    AFTER UPDATE OF scope,anchors,excerpt,fix_summary ON failure_records BEGIN
        INSERT INTO failure_records_fts(failure_records_fts,rowid,scope,anchors,excerpt,fix_summary)
        VALUES('delete',old.id,old.scope,old.anchors,old.excerpt,old.fix_summary);
        INSERT INTO failure_records_fts(rowid,scope,anchors,excerpt,fix_summary)
        VALUES(new.id,new.scope,new.anchors,new.excerpt,new.fix_summary);
    END""",
)
# ``settings`` key of a dashboard request to delete a repository's failure records.
FAILURE_DELETE = "failure_memory_delete:"
# The finished sources the failure memory has not read: runs that failed and those with a
# mergeCraft step, whose review summary is kept, and every lane attempt.
UNCAPTURED_RUN = """finished IS NOT NULL AND (state IN ('failure','error')
        OR (state NOT IN ('queued','running') AND steps LIKE '%"mergeCraft"%'))
    AND NOT EXISTS(SELECT 1 FROM failure_captured WHERE kind='run' AND ref=runs.id)"""
UNCAPTURED_ATTEMPT = """finished IS NOT NULL
    AND NOT EXISTS(SELECT 1 FROM failure_captured AS c WHERE c.kind='attempt' AND c.ref=lane_attempts.id)"""
_SELECT = re.compile(r"\s*SELECT\b", re.IGNORECASE)
UPSERT_LANE_PR = """INSERT INTO lane_prs(repo,number,lane,kind,state,head,base,reason,title,author,created,updated)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT(repo,number) DO UPDATE SET
        lane=excluded.lane,kind=excluded.kind,state=excluded.state,head=excluded.head,
        base=excluded.base,reason=excluded.reason,title=excluded.title,author=excluded.author,
        updated=excluded.updated"""
INSERT_LANE_PROMOTION = """INSERT INTO lane_promotions(id,repo,lane,branch,number,head,state,included,reason,created,finished)
    VALUES(?,?,?,?,?,?,?,?,?,?,?)"""


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class RetryLimitReached(RuntimeError):
    pass


class PullRequestPaused(RuntimeError):
    pass


class RevisionChanged(RuntimeError):
    """An operator's approval named a revision that is no longer the PR's current one."""


def lane_pauses(db: sqlite3.Connection, repo: str) -> dict[str, dict]:
    """The stored pause reasons of the repository's lanes (``Store.lane_pause_reasons``)."""
    row = db.execute("SELECT value FROM settings WHERE key=?", (f"lane_paused:{repo}",)).fetchone()
    try:
        value = json.loads(row[0]) if row else {}
    except ValueError:
        value = {}
    if not isinstance(value, dict):
        return {}
    return {
        lane: {"reason": str(entry.get("reason") or ""), "at": entry.get("at")}
        for lane, entry in value.items()
        if isinstance(entry, dict)
    }


def save_lane_pauses(db: sqlite3.Connection, repo: str, value: dict[str, dict]):
    if not value:
        db.execute("DELETE FROM settings WHERE key=?", (f"lane_paused:{repo}",))
        return
    db.execute(
        "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"lane_paused:{repo}", json.dumps(value)),
    )


class _Writer:
    def __init__(self, path: Path):
        # Only the lock holder may use the connection, including commit and shutdown.
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.users = 0


_writers: dict[tuple[int, Path], _Writer] = {}
_registry_lock = threading.RLock()


def _schema(db: sqlite3.Connection, script: str):
    # executescript would implicitly commit the migration and release its write lock.
    for statement in script.split(";"):
        if statement.strip():
            db.execute(statement)


def has_fts5(db: sqlite3.Connection) -> bool:
    try:
        return bool(db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0])
    except sqlite3.OperationalError:
        return False  # A build without compile-option diagnostics.


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._key = os.getpid(), path.resolve()
        with _registry_lock:
            if self._key not in _writers:
                _writers[self._key] = _Writer(self._key[1])
            self._writer = _writers[self._key]
            self._writer.users += 1
            self._closed = False
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise
        self._missing_pr_observations: set[str] = set()

    def _initialize(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            path = self.path
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError("Database is newer than this my-ci release")
            if 0 < version < SCHEMA_VERSION:
                backup = path.with_suffix(f".pre-v{version + 1}.sqlite")
                if not backup.exists():
                    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    os.close(fd)
                    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
                        source.backup(target)
            _schema(
                db,
                """
                CREATE TABLE IF NOT EXISTS auth_signup_attempts (
                    address_hash TEXT PRIMARY KEY, attempts INTEGER NOT NULL, resets_at REAL NOT NULL,
                    reservation TEXT UNIQUE, reserved_until REAL
                );
                CREATE INDEX IF NOT EXISTS signup_reserved_until ON auth_signup_attempts(reserved_until);
                CREATE TABLE IF NOT EXISTS repos (
                    name TEXT PRIMARY KEY, data TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
                    config TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS prs (
                    repo TEXT NOT NULL, number INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY(repo, number)
                );
                CREATE TABLE IF NOT EXISTS backup_ci (
                    repo TEXT NOT NULL, number INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
                    workflow TEXT NOT NULL, since REAL NOT NULL, idle INTEGER NOT NULL, message TEXT NOT NULL,
                    PRIMARY KEY(repo, number)
                );
                CREATE TABLE IF NOT EXISTS pr_execution (
                    repo TEXT NOT NULL, number INTEGER NOT NULL,
                    paused INTEGER NOT NULL, generation INTEGER NOT NULL,
                    github_label_cleanup INTEGER NOT NULL DEFAULT 0,
                    github_actions_pending INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(repo, number)
                );
                CREATE TABLE IF NOT EXISTS dashboard_pr_status (
                    repo TEXT NOT NULL, number INTEGER NOT NULL,
                    merged INTEGER NOT NULL, checked REAL NOT NULL,
                    PRIMARY KEY(repo, number)
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, pr INTEGER NOT NULL,
                    head TEXT NOT NULL, base TEXT NOT NULL, attempt INTEGER NOT NULL,
                    state TEXT NOT NULL, created REAL NOT NULL, started REAL, finished REAL,
                    snapshot TEXT NOT NULL, config TEXT NOT NULL, steps TEXT NOT NULL DEFAULT '[]',
                    message TEXT NOT NULL DEFAULT '', cancel INTEGER NOT NULL DEFAULT 0,
                    publish_error TEXT NOT NULL DEFAULT '', published INTEGER NOT NULL DEFAULT 0,
                    end_reason TEXT NOT NULL DEFAULT '',
                    UNIQUE(repo, pr, head, base, attempt)
                );
                CREATE TABLE IF NOT EXISTS orphaned_revisions (
                    repo TEXT NOT NULL, pr INTEGER NOT NULL, since REAL NOT NULL, PRIMARY KEY(repo,pr)
                );
                CREATE TABLE IF NOT EXISTS revision_attempts (
                    repo TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL, base TEXT NOT NULL,
                    attempts INTEGER NOT NULL, recoveries INTEGER NOT NULL DEFAULT 0,
                    approved INTEGER NOT NULL DEFAULT 0,
                    pause_interrupted INTEGER NOT NULL DEFAULT 0,
                    resumes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(repo,pr,head,base)
                );
                CREATE TABLE IF NOT EXISTS secrets (
                    repo TEXT NOT NULL, name TEXT NOT NULL, ciphertext TEXT NOT NULL,
                    PRIMARY KEY(repo, name)
                );
                CREATE INDEX IF NOT EXISTS run_queue ON runs(state, created);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workflow_versions (
                    repo TEXT NOT NULL, path TEXT NOT NULL, version INTEGER NOT NULL,
                    content TEXT NOT NULL, source_ref TEXT NOT NULL, created REAL NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(repo,path,version)
                );
                CREATE TABLE IF NOT EXISTS run_events (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, timestamp REAL NOT NULL,
                    phase TEXT NOT NULL, job TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_run ON run_events(run_id,id);
                CREATE INDEX IF NOT EXISTS events_run_time ON run_events(run_id,timestamp,id);
                CREATE INDEX IF NOT EXISTS events_time ON run_events(timestamp,id);
                CREATE TABLE IF NOT EXISTS legacy_log_imports (run_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS legacy_log_events (
                    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, timestamp REAL NOT NULL,
                    level TEXT NOT NULL, message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS legacy_log_time ON legacy_log_events(timestamp,id);
                CREATE INDEX IF NOT EXISTS legacy_log_run_time ON legacy_log_events(run_id,timestamp,id);
                CREATE TABLE IF NOT EXISTS run_usage (
                    run_id TEXT PRIMARY KEY, repo TEXT NOT NULL, created REAL NOT NULL,
                    cpu_seconds REAL NOT NULL DEFAULT 0, peak_memory_bytes INTEGER NOT NULL DEFAULT 0,
                    samples INTEGER NOT NULL DEFAULT 0, last_sample REAL,
                    duration_seconds REAL NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'running'
                );
                CREATE TABLE IF NOT EXISTS resource_samples (
                    run_id TEXT NOT NULL, timestamp REAL NOT NULL, cpu_percent REAL NOT NULL,
                    memory_bytes INTEGER NOT NULL, PRIMARY KEY(run_id,timestamp)
                );
                INSERT OR IGNORE INTO run_usage(run_id,repo,created,duration_seconds,state)
                    SELECT id,repo,created,MAX(0,COALESCE(finished-started,0)),state FROM runs WHERE started IS NOT NULL;
                CREATE TABLE IF NOT EXISTS lane_prs (
                    repo TEXT NOT NULL, number INTEGER NOT NULL, lane TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'routed',
                    state TEXT NOT NULL,
                    head TEXT NOT NULL DEFAULT '', base TEXT NOT NULL DEFAULT '',
                    klass TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    fix_attempts INTEGER NOT NULL DEFAULT 0,
                    request TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY (repo, number)
                );
                CREATE TABLE IF NOT EXISTS lane_attempts (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, number INTEGER NOT NULL, lane TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    head_before TEXT NOT NULL, head_after TEXT NOT NULL DEFAULT '',
                    klass TEXT NOT NULL DEFAULT '', checks TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT 'running',
                    cost_usd REAL NOT NULL DEFAULT 0, started REAL NOT NULL, finished REAL
                );
                CREATE INDEX IF NOT EXISTS lane_attempts_pr ON lane_attempts(repo, number, started);
                CREATE TABLE IF NOT EXISTS lane_promotions (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, lane TEXT NOT NULL,
                    branch TEXT NOT NULL, number INTEGER, head TEXT NOT NULL,
                    state TEXT NOT NULL,
                    included TEXT NOT NULL DEFAULT '[]',
                    reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL, finished REAL,
                    paused INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS editor_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at REAL NOT NULL,
                    actor TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    action TEXT NOT NULL,
                    changed TEXT NOT NULL,
                    result TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS editor_audit_repo ON editor_audit(repo, id);
            """,
            )
            if "paused" not in {r[1] for r in db.execute("PRAGMA table_info(lane_promotions)")}:
                # Whether the promotion's reason is why it paused its lane (shown only while paused).
                db.execute("ALTER TABLE lane_promotions ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
            if "end_reason" not in {r[1] for r in db.execute("PRAGMA table_info(runs)")}:
                db.execute("ALTER TABLE runs ADD COLUMN end_reason TEXT NOT NULL DEFAULT ''")
            budget_columns = {r[1] for r in db.execute("PRAGMA table_info(revision_attempts)")}
            if "recoveries" not in budget_columns:
                db.execute("ALTER TABLE revision_attempts ADD COLUMN recoveries INTEGER NOT NULL DEFAULT 0")
            if "approved" not in budget_columns:
                # Whether an operator started this revision; nothing earlier recorded that.
                db.execute("ALTER TABLE revision_attempts ADD COLUMN approved INTEGER NOT NULL DEFAULT 0")
            for column in ("pause_interrupted", "resumes"):
                if column not in budget_columns:
                    db.execute(
                        f"ALTER TABLE revision_attempts ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
                    )
            if version == 3:
                # The previous release re-ran these system-ended runs by matching their
                # message; keep them recoverable now that the reason is a column.
                for message, reason in (
                    ("PR changed, closed, or became a draft", "pr_inactive"),
                    ("Repository disabled", "repo_disabled"),
                ):
                    db.execute(
                        "UPDATE runs SET end_reason=? WHERE state='cancelled' AND message=? AND end_reason=''",
                        (reason, message),
                    )
                # Crash recovery, and the graceful stop that an upgrade itself performs.
                db.execute(
                    "UPDATE runs SET end_reason='worker_interrupted' WHERE state IN ('error','failure') "
                    "AND end_reason='' AND (message LIKE '%Execution worker restarted; retry this run%' "
                    "OR message LIKE '%Controller stopped during execution; retry this run%')"
                )
            if version < SCHEMA_VERSION:
                _schema(
                    db,
                    """
                    CREATE TABLE IF NOT EXISTS agent_tokens (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        scopes TEXT NOT NULL,
                        salt TEXT NOT NULL,
                        token_hash TEXT NOT NULL,
                        created REAL NOT NULL,
                        expires_at REAL,
                        last_used_at REAL,
                        revoked_at REAL
                    );
                    CREATE TABLE IF NOT EXISTS agent_token_audit (
                        id INTEGER PRIMARY KEY,
                        token_id TEXT NOT NULL,
                        timestamp REAL NOT NULL,
                        action TEXT NOT NULL,
                        path TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS agent_token_audit_token ON agent_token_audit(token_id, id);
                """,
                )
            if version < 9:
                _schema(
                    db,
                    """
                    CREATE TABLE IF NOT EXISTS auth_users (
                        id TEXT PRIMARY KEY,
                        email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        password_hash TEXT NOT NULL DEFAULT '',
                        github_login TEXT UNIQUE,
                        provider TEXT NOT NULL,
                        created REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS auth_sessions (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        csrf_token TEXT NOT NULL,
                        created REAL NOT NULL,
                        expires_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS auth_sessions_user ON auth_sessions(user_id);
                    CREATE TABLE IF NOT EXISTS auth_oauth_states (
                        state TEXT PRIMARY KEY,
                        created REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS auth_login_attempts (
                        key TEXT PRIMARY KEY,
                        failures INTEGER NOT NULL,
                        locked_until REAL
                    );
                """,
                )
            if version < 10:
                _schema(
                    db,
                    """
                    CREATE TABLE IF NOT EXISTS auth_pending_signups (
                        email TEXT NOT NULL COLLATE NOCASE PRIMARY KEY,
                        token_hash TEXT NOT NULL UNIQUE,
                        created REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        used INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS auth_pending_token ON auth_pending_signups(token_hash);
                """,
                )
            if version < 14:
                if "provider_id" not in {row[1] for row in db.execute("PRAGMA table_info(auth_users)")}:
                    # Rebuild to drop the unique constraint on mutable GitHub logins.
                    _schema(
                        db,
                        """
                        CREATE TABLE auth_users_v14 (
                            id TEXT PRIMARY KEY,
                            email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                            password_hash TEXT NOT NULL DEFAULT '',
                            github_login TEXT,
                            provider TEXT NOT NULL,
                            created REAL NOT NULL,
                            provider_id INTEGER CHECK(provider_id IS NULL OR
                                (typeof(provider_id)='integer' AND provider_id>0)),
                            UNIQUE(provider,provider_id)
                        );
                        INSERT INTO auth_users_v14(id,email,password_hash,github_login,provider,created)
                            SELECT id,email,password_hash,github_login,provider,created FROM auth_users;
                        DROP TABLE auth_users;
                        ALTER TABLE auth_users_v14 RENAME TO auth_users;
                        DELETE FROM auth_sessions WHERE user_id IN
                            (SELECT id FROM auth_users WHERE provider='github');
                    """,
                    )
                db.execute("DROP TABLE IF EXISTS auth_oauth_states")
                db.execute("""CREATE TABLE auth_oauth_states (
                    state TEXT PRIMARY KEY, created REAL NOT NULL,
                    challenge TEXT NOT NULL, next_path TEXT NOT NULL
                )""")
            if version == 5:
                # Agent tokens issued before id-prefixed format use PBKDF2 over the full
                # secret; revoke them so operators create new mci_<id>.<secret> tokens.
                db.execute(
                    "UPDATE agent_tokens SET revoked_at=created WHERE salt != '' AND revoked_at IS NULL"
                )
            if version in (1, 2):
                # One-time backfill for databases that predate the budget table. Running it on
                # every start would bill unbilled automatic recoveries against the retry budget.
                db.execute(
                    """INSERT INTO revision_attempts(repo,pr,head,base,attempts)
                    SELECT repo,pr,head,base,MAX(attempt) FROM runs GROUP BY repo,pr,head,base
                    ON CONFLICT(repo,pr,head,base) DO UPDATE SET
                        attempts=MAX(revision_attempts.attempts,excluded.attempts)"""
                )
            if version < 16:
                _schema(
                    db,
                    """
                    CREATE TABLE IF NOT EXISTS run_timings (
                        run_id TEXT NOT NULL,
                        repo TEXT NOT NULL,
                        created REAL NOT NULL,
                        level TEXT NOT NULL,
                        workflow TEXT NOT NULL DEFAULT '',
                        job TEXT NOT NULL DEFAULT '',
                        step TEXT NOT NULL DEFAULT '',
                        duration_seconds REAL NOT NULL,
                        gating INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (run_id, level, workflow, job, step)
                    );
                    CREATE INDEX IF NOT EXISTS run_timings_created ON run_timings(created);
                    CREATE INDEX IF NOT EXISTS run_timings_repo ON run_timings(repo, created);
                """,
                )
                from localci.timing_analytics import backfill_run_timings

                backfill_run_timings(db)
            if version < 17:
                _schema(db, FAILURE_MEMORY_SCHEMA)
                if has_fts5(db):
                    for statement in FAILURE_INDEX_SCHEMA:
                        db.execute(statement)
                else:
                    # Failures are still recorded; they can only be matched by signature.
                    db.execute(
                        "INSERT INTO settings VALUES('failure_memory_index','unavailable') "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                    )
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def __del__(self):
        if not getattr(self, "_closed", True):
            # A live context holds self, so finalization cannot race our
            # own writes. Do not wait on a different Store's active writer.
            self._release()

    def close(self):
        """Permanently close this handle. Other stores keep their shared writer."""
        with self._writer.lock:
            self._release()

    def _release(self):
        with _registry_lock:
            if not self._closed:
                self._closed = True
                self._writer.users -= 1
                if not self._writer.users:
                    del _writers[self._key]
                    self._writer.db.close()

    @contextmanager
    def writer(self):
        # Coordinate filesystem initialization across processes as well.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield

    @contextmanager
    def connect(self, *, write: bool = True):
        if self._closed:
            raise sqlite3.ProgrammingError("Store closed")
        if self._key[0] != os.getpid():
            raise sqlite3.ProgrammingError("Open a new Store in this process")
        if not write:
            with closing(sqlite3.connect(self.path, timeout=30)) as db:
                db.row_factory = sqlite3.Row
                yield db
            return
        if not self._writer.lock.acquire(timeout=30):
            raise TimeoutError("my-ci database writer did not become available")
        try:
            if self._closed:
                raise sqlite3.ProgrammingError("Store closed")
            with self._writer.db as db:
                yield db
        finally:
            self._writer.lock.release()

    def rows(self, sql: str, args: tuple = (), *, readonly: bool | None = None) -> list[dict[str, Any]]:
        # WAL reader lock races can return SQLITE_PROTOCOL despite busy_timeout.
        # Retry only reads on a fresh connection, never ambiguous mutations or
        # unrelated database failures. A metadata poll must survive a brief race.
        # A statement whose first keyword is SELECT cannot write. Anything else
        # (WITH can front a mutation) is retried only when the caller passes
        # readonly=True.
        if readonly is None:
            readonly = _SELECT.match(sql) is not None
        attempt = 0
        while True:
            try:
                with self.connect(write=not readonly) as db:
                    return [dict(r) for r in db.execute(sql, args)]
            except sqlite3.OperationalError as exc:
                if (
                    getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_PROTOCOL
                    or not readonly
                    or attempt >= 4
                ):
                    raise
                # Some callers run on the event loop. Never block it: retry at
                # once there, and back off only in worker threads.
                if not _on_event_loop():
                    time.sleep(0.02 * 2**attempt)
                attempt += 1

    def execute(self, sql: str, args: tuple = ()):
        with self.connect() as db:
            db.execute(sql, args)

    def prune_history(
        self,
        now: float,
        cutoff: float,
        failure_memory_days: int = FAILURE_MEMORY_DAYS,
        *,
        hold_uncaptured: bool = False,
    ) -> tuple[list[str], dict[str, float]]:
        """Commit linked history before releasing any corresponding files. With
        ``hold_uncaptured`` the runs and lane attempts of a pull request stay while the
        failure memory has yet to read one of them: the others can say what fixed it."""
        held_runs = held_attempts = ""
        if hold_uncaptured:
            held_runs = f"AND (repo,pr) NOT IN (SELECT repo,pr FROM runs WHERE {UNCAPTURED_RUN})"
            held_attempts = (
                f"AND (repo,number) NOT IN (SELECT repo,number FROM lane_attempts WHERE {UNCAPTURED_ATTEMPT})"
            )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM run_usage WHERE created<? AND NOT EXISTS (SELECT 1 FROM runs WHERE id=run_id AND state IN ('queued','running'))",
                (now - 90 * 86400,),
            )
            db.execute("DELETE FROM run_timings WHERE created<?", (now - 90 * 86400,))
            # Publication retries end at the retention age. Delete unpublished
            # terminal runs in the same transaction as their events.
            expired = [
                r[0]
                for r in db.execute(
                    f"SELECT id FROM runs WHERE finished<? AND state NOT IN ('queued','running') {held_runs}",
                    (cutoff,),
                )
            ]
            # run_timings outlives its run, as run_usage does: analytics cover 90 days.
            for table in ("run_events", "resource_samples", "legacy_log_events", "legacy_log_imports"):
                db.executemany(f"DELETE FROM {table} WHERE run_id=?", ((rid,) for rid in expired))
            db.executemany("DELETE FROM runs WHERE id=?", ((rid,) for rid in expired))
            db.execute(
                """DELETE FROM dashboard_pr_status WHERE checked<? AND NOT EXISTS (
                SELECT 1 FROM runs WHERE repo=dashboard_pr_status.repo AND pr=dashboard_pr_status.number
            )""",
                (cutoff,),
            )

            # A missing snapshot alone is not evidence that a PR closed. Start
            # a fresh grace period only after all live references disappear.
            live = """SELECT repo,number FROM prs UNION SELECT repo,pr FROM runs
                UNION SELECT repo,number FROM lane_prs WHERE state NOT IN ('merged','released')
                UNION SELECT repo,number FROM pr_execution WHERE paused=1"""
            db.execute(f"DELETE FROM orphaned_revisions WHERE (repo,pr) IN ({live})")
            db.execute(
                f"""INSERT OR IGNORE INTO orphaned_revisions
                SELECT DISTINCT repo,pr,? FROM revision_attempts WHERE (repo,pr) NOT IN ({live})""",
                (now,),
            )
            grace = now - 90 * 86400
            db.execute(
                """DELETE FROM revision_attempts WHERE (repo,pr) IN (
                SELECT repo,pr FROM orphaned_revisions WHERE since<?)""",
                (grace,),
            )
            db.execute("DELETE FROM orphaned_revisions WHERE since<?", (grace,))

            # Runs embed the selected override version. Preserve the high water
            # mark even if the latest version has been disabled.
            db.execute(
                """WITH used AS (
                SELECT runs.repo,w.key AS path,json_extract(w.value,'$.version') AS version
                FROM runs,json_each(runs.config,'$.workflow_overrides') w
                WHERE w.type='object' AND json_extract(w.value,'$.version') IS NOT NULL
                UNION SELECT repo,path,max(version) FROM workflow_versions GROUP BY repo,path
            ) DELETE FROM workflow_versions WHERE active=0 AND created<?
                AND (repo,path,version) NOT IN used""",
                (now - WORKFLOW_HISTORY_SECONDS,),
            )

            finished = dict(db.execute("SELECT id,finished FROM lane_attempts WHERE finished IS NOT NULL"))
            # Adopt legacy agent provenance before dropping historical evidence.
            db.execute(
                """INSERT OR IGNORE INTO settings(key,value)
                SELECT 'agent_head:'||lower(repo)||':'||number||':'||head_after,'1'
                FROM lane_attempts WHERE finished<? AND kind IN ('fix','base-fix') AND head_after!=''""",
                (cutoff,),
            )
            db.execute(
                f"""DELETE FROM lane_attempts AS a WHERE finished<? {held_attempts}
                AND NOT (kind IN ('fix','base-fix') AND outcome='pushed' AND head_after='')
                AND NOT EXISTS(SELECT 1 FROM prs WHERE repo=a.repo AND number=a.number)
                AND NOT EXISTS(SELECT 1 FROM runs WHERE repo=a.repo AND pr=a.number)
                AND NOT EXISTS(SELECT 1 FROM lane_prs WHERE repo=a.repo AND number=a.number
                    AND state NOT IN ('released','merged'))
                AND NOT EXISTS(SELECT 1 FROM lane_attempts b WHERE b.repo=a.repo AND b.number=a.number
                    AND b.finished IS NULL)""",
                (cutoff,),
            )
            # Merged inclusion lists still deduplicate the next promotion.
            db.execute(
                """DELETE FROM lane_promotions AS p WHERE finished<? AND created<?
                AND state!='open' AND paused=0
                AND NOT EXISTS(SELECT 1 FROM prs WHERE repo=p.repo AND number=p.number)
                AND NOT EXISTS(SELECT 1 FROM lane_prs WHERE repo=p.repo AND number=p.number
                    AND state NOT IN ('released','merged'))
                AND NOT (state='merged' AND EXISTS(
                    SELECT 1 FROM json_each(p.included) i JOIN lane_prs l
                    ON l.repo=p.repo AND l.lane=p.lane AND l.number=i.value))""",
                (cutoff, cutoff),
            )
            # An error in the failure memory must never keep a run, a log or an attempt.
            db.execute("SAVEPOINT failure_memory")
            try:
                self._prune_failure_memory(db, now, cutoff, failure_memory_days)
            except Exception:
                db.execute("ROLLBACK TO failure_memory")
                log.warning("Could not prune the failure memory", exc_info=True)
            db.execute("RELEASE failure_memory")
            return expired, finished

    @staticmethod
    def _prune_failure_memory(db: sqlite3.Connection, now: float, cutoff: float, days: int):
        if not days:
            Store._clear_failure_memory(db)
            return
        oldest = now - days * 86400
        # ``created`` is never later than ``last_seen``, and it is indexed.
        db.execute("DELETE FROM failure_records WHERE created<? AND last_seen<?", (oldest, oldest))
        db.execute("DELETE FROM review_summaries WHERE created<?", (oldest,))
        # A marker outlives its source: without it a retained source would count twice.
        db.execute(
            """DELETE FROM failure_captured WHERE at<?
            AND NOT (kind='run' AND EXISTS(SELECT 1 FROM runs WHERE runs.id=ref))
            AND NOT (kind='attempt' AND EXISTS(SELECT 1 FROM lane_attempts AS a WHERE a.id=ref))""",
            (cutoff - 86400,),
        )
        for table, order in (
            ("failure_records", "outcome='resolved',last_seen,rowid"),
            ("review_summaries", "created,rowid"),
        ):
            excess = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] - FAILURE_RECORD_LIMIT
            if excess > 0:
                db.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} ORDER BY {order} LIMIT ?)",
                    (excess,),
                )

    @staticmethod
    def _clear_failure_memory(db: sqlite3.Connection):
        for table in ("failure_records", "review_summaries", "failure_captured"):
            db.execute(f"DELETE FROM {table}")

    def clear_failure_memory(self):
        """Delete everything the failure memory holds: it is turned off."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._clear_failure_memory(db)

    def uncaptured_runs(self, limit: int) -> list[dict]:
        """Finished runs the failure memory has not read, oldest first."""
        return self.rows(
            f"SELECT * FROM runs WHERE {UNCAPTURED_RUN} ORDER BY finished,rowid LIMIT ?", (limit,)
        )

    def uncaptured_attempts(self, limit: int) -> list[dict]:
        return self.rows(
            f"SELECT * FROM lane_attempts WHERE {UNCAPTURED_ATTEMPT} ORDER BY finished,rowid LIMIT ?",
            (limit,),
        )

    @staticmethod
    def add_failure_records(db: sqlite3.Connection, records: list[dict]):
        """Insert records in the caller's transaction. The same failure of the same head is
        one record; seen again after it was resolved, it is unresolved again."""
        for record in records:
            names = ",".join(record)
            values = ",".join(f":{name}" for name in record)
            db.execute(
                f"""INSERT INTO failure_records({names}) VALUES({values})
                ON CONFLICT(repo,source,pr,head,signature) DO UPDATE SET
                    occurrences=occurrences+1,
                    run_id=excluded.run_id,attempt_id=excluded.attempt_id,
                    created=MIN(created,excluded.created),last_seen=MAX(last_seen,excluded.last_seen),
                    outcome=CASE WHEN excluded.last_seen>resolved THEN 'unresolved' ELSE outcome END,
                    fix_kind=CASE WHEN excluded.last_seen>resolved THEN '' ELSE fix_kind END,
                    fix_ref=CASE WHEN excluded.last_seen>resolved THEN '' ELSE fix_ref END,
                    fix_commit=CASE WHEN excluded.last_seen>resolved THEN '' ELSE fix_commit END,
                    fix_summary=CASE WHEN excluded.last_seen>resolved THEN '' ELSE fix_summary END,
                    resolved=CASE WHEN excluded.last_seen>resolved THEN NULL ELSE resolved END""",
                record,
            )

    @staticmethod
    def add_review_summary(db: sqlite3.Connection, summary: dict):
        db.execute(
            """INSERT OR REPLACE INTO review_summaries
                (run_id,repo,pr,head,verdict,finding_count,severities,fingerprints,created)
            VALUES(:run_id,:repo,:pr,:head,:verdict,:finding_count,:severities,:fingerprints,:created)""",
            summary,
        )

    @staticmethod
    def mark_failure_captured(db: sqlite3.Connection, kind: str, ref: str, at: float, note: str = ""):
        """Record that a ``run`` or ``attempt`` was read, with why it left nothing."""
        db.execute("INSERT OR REPLACE INTO failure_captured VALUES(?,?,?,?)", (kind, ref, at, note))

    def resolve_failure_records(self, fixes: list[dict]):
        """Store what fixed each record (``id``, ``kind``, ``ref``, ``commit``, ``summary``,
        ``resolved``). A record already resolved keeps its fix."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany(
                """UPDATE failure_records SET outcome='resolved',fix_kind=:kind,fix_ref=:ref,
                fix_commit=:commit,fix_summary=:summary,resolved=:resolved
                WHERE id=:id AND outcome='unresolved'""",
                fixes,
            )

    def purge_failure_records(self, repo: str) -> int:
        """Delete a repository's records and review summaries, and return how many records
        went. The capture markers stay, so a run still retained is not recorded again. The
        operator's request to do so, if there is one, is spent in the same transaction."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM review_summaries WHERE repo=?", (repo,))
            db.execute("DELETE FROM settings WHERE key=?", (FAILURE_DELETE + repo,))
            return db.execute("DELETE FROM failure_records WHERE repo=?", (repo,)).rowcount

    def reclaim_space(self):
        """Best effort, only for small idle databases with substantial free pages."""
        with self.connect() as db:
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            size = pages * db.execute("PRAGMA page_size").fetchone()[0]
            free = db.execute("PRAGMA freelist_count").fetchone()[0]
            if (
                size > 128 * 1024**2
                or free < max(64, pages // 4)
                or db.execute("SELECT 1 FROM runs WHERE state IN ('running','queued') LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM lane_attempts WHERE finished IS NULL LIMIT 1").fetchone()
                or shutil.disk_usage(self.path.parent).free < 3 * size + 64 * 1024**2
            ):
                return
            timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            db.execute("PRAGMA busy_timeout=0")
            try:
                if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return
                db.execute("VACUUM")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.execute(f"PRAGMA busy_timeout={timeout}")

    @contextmanager
    def _telemetry(self):
        # Only high-volume logs and usage samples may lose recent data on a
        # power failure. Commit before restoring FULL under the same writer lock.
        with self.connect() as db:
            db.execute("PRAGMA synchronous=NORMAL")
            try:
                with db:
                    yield db
            finally:
                db.execute("PRAGMA synchronous=FULL")

    def append_events(self, rows: list[tuple]):
        if not rows:
            return
        with self._telemetry() as db:
            db.executemany(
                "INSERT INTO run_events(run_id,timestamp,phase,job,level,message) VALUES(?,?,?,?,?,?)",
                rows,
            )

    def discover(self, repos: list[dict]):
        with self.connect() as db:
            for repo in repos:
                db.execute(
                    "INSERT INTO repos(name,data) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET data=excluded.data",
                    (repo["full_name"], json.dumps(repo)),
                )

    def replace_prs(self, repo: str, prs: list[dict]):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM prs WHERE repo=?", (repo,))
            db.executemany(
                "INSERT INTO prs(repo,number,data) VALUES(?,?,?)",
                [(repo, pr["number"], json.dumps(pr)) for pr in prs],
            )
            db.execute(
                "DELETE FROM orphaned_revisions WHERE repo=? AND pr IN (SELECT number FROM prs WHERE repo=?)",
                (repo, repo),
            )
            db.execute(
                "DELETE FROM backup_ci WHERE repo=? AND number NOT IN (SELECT number FROM prs WHERE repo=?)",
                (repo, repo),
            )
            db.execute(
                """DELETE FROM dashboard_pr_status WHERE repo=? AND merged=0 AND number IN (
                    SELECT number FROM prs WHERE repo=?
                )""",
                (repo, repo),
            )

    def dashboard_pr_execution(self) -> dict[tuple[str, int], dict]:
        return {
            (row["repo"], row["number"]): row
            for row in self.rows(
                "SELECT repo,number,paused,github_actions_pending FROM pr_execution "
                "WHERE paused=1 OR github_actions_pending=1"
            )
        }

    def pr_execution_state(self, repo: str, number: int) -> tuple[bool, int]:
        rows = self.rows(
            "SELECT paused,generation FROM pr_execution WHERE repo=? AND number=?", (repo, number)
        )
        return (bool(rows[0]["paused"]), rows[0]["generation"]) if rows else (False, 0)

    def pr_execution_generations(self, repo: str) -> dict[int, int]:
        return {
            row["number"]: row["generation"]
            for row in self.rows("SELECT number,generation FROM pr_execution WHERE repo=?", (repo,))
        }

    def set_pr_paused(self, repo: str, number: int, *, paused: bool, github_actions: bool = False) -> bool:
        """Apply local control and record any GitHub label that may need cleanup."""

        key = (repo, number)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM prs WHERE repo=? AND number=? "
                "UNION ALL SELECT 1 FROM runs WHERE repo=? AND pr=? "
                "UNION ALL SELECT 1 FROM pr_execution WHERE repo=? AND number=? LIMIT 1",
                (*key, *key, *key),
            ).fetchone():
                raise KeyError(key)
            change = db.execute(
                """INSERT INTO pr_execution(repo,number,paused,generation,github_label_cleanup)
                VALUES(?,?,?,1,?) ON CONFLICT(repo,number) DO UPDATE SET
                    paused=excluded.paused,
                    generation=generation+(paused!=excluded.paused),
                    github_label_cleanup=MAX(github_label_cleanup,excluded.github_label_cleanup)
                RETURNING github_label_cleanup""",
                (*key, int(paused), int(paused and github_actions)),
            ).fetchone()
            sync_actions = github_actions or (not paused and bool(change["github_label_cleanup"]))
            db.execute(
                "UPDATE pr_execution SET github_actions_pending=? WHERE repo=? AND number=?",
                (int(sync_actions), *key),
            )
            if paused:
                for run in db.execute(
                    "SELECT id FROM runs WHERE repo=? AND pr=? AND state IN ('queued','running')", key
                ).fetchall():
                    self._request_cancel(db, run["id"], PR_PAUSED, PR_PAUSED_MESSAGE)
            return sync_actions

    def confirm_pr_actions_synced(self, repo: str, number: int, *, paused: bool) -> None:
        self.execute(
            "UPDATE pr_execution SET github_actions_pending=0,github_label_cleanup=? "
            "WHERE repo=? AND number=? AND paused=?",
            (int(paused), repo, number, int(paused)),
        )

    def dashboard_pr_status_candidates(self, cutoff: float) -> list[dict]:
        # Check only PRs whose runs can appear in the Overview. Prefer unknown PRs.
        return self.rows(
            f"""SELECT r.repo,r.pr FROM ({DASHBOARD_LATEST_RUNS}) r
            LEFT JOIN repos ON repos.name=r.repo
            LEFT JOIN dashboard_pr_status status ON status.repo=r.repo AND status.number=r.pr
            LEFT JOIN prs open_pr ON open_pr.repo=r.repo AND open_pr.number=r.pr
                AND (repos.enabled OR json_extract(repos.config,'$.watch_only'))
                AND repos.error=''
            WHERE status.merged IS NOT 1 AND (status.checked IS NULL OR status.checked<?)
                AND open_pr.number IS NULL
            ORDER BY status.checked,r.created DESC LIMIT 5""",
            (cutoff,),
        )

    def record_dashboard_pr_status(self, repo: str, number: int, merged: bool) -> None:
        # GitHub merges are permanent. A late lookup must never replace a confirmed merge.
        self.execute(
            """INSERT INTO dashboard_pr_status VALUES(?,?,?,?)
            ON CONFLICT(repo,number) DO UPDATE SET
                merged=MAX(merged,excluded.merged),checked=excluded.checked""",
            (repo, number, merged, time.time()),
        )

    def repo(self, name: str) -> dict:
        rows = self.rows("SELECT * FROM repos WHERE name=?", (name,))
        if not rows:
            raise KeyError(name)
        return rows[0]

    def watched_repos(self) -> list[dict]:
        """Repositories whose open PRs are synced and shown: those that run checks
        locally (``enabled``) and those that are only watched. A watched-only repository
        stays disabled, so every path that queues or retries a run refuses it. A stored
        config that is not an object watches nothing."""
        watched = []
        for repo in self.rows("SELECT * FROM repos ORDER BY name"):
            config = json.loads(repo["config"])
            if repo["enabled"] or (isinstance(config, dict) and config.get("watch_only")):
                watched.append(repo)
        return watched

    def integrations(self) -> dict:
        """Optional add-ons chosen in Settings. mergeCraft review is off until added,
        except on an installation that already reviews a repository with it."""
        rows = self.rows("SELECT value FROM settings WHERE key='integrations'")
        value = json.loads(rows[0]["value"]) if rows else {}
        if "mergecraft" not in value:
            value["mergecraft"] = any(
                json.loads(repo["config"]).get("review") for repo in self.rows("SELECT config FROM repos")
            )
        if "agent_access" not in value:
            value["agent_access"] = False
        return value

    def keep_integrations(self) -> dict:
        """Record the add-ons before a repository change can alter what they derive from:
        turning review off in the last repository must not remove mergeCraft too."""
        value = self.integrations()
        self.execute("INSERT OR IGNORE INTO settings VALUES('integrations',?)", (json.dumps(value),))
        return value

    def save_integrations(self, value: dict) -> list[str]:
        """Store the add-ons. Removing mergeCraft turns its review off in every repository
        (runs already queued keep their snapshot) and returns the repositories changed.
        A running repository that has nothing but the review to run is refused instead,
        so that removing an add-on never leaves it enabled with no checks."""
        changed = []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not value.get("mergecraft"):
                repos = [
                    (row["name"], row["enabled"], json.loads(row["config"]))
                    for row in db.execute("SELECT name,enabled,config FROM repos ORDER BY name")
                ]
                gated = [name for name, _, config in repos if config.get("ci_requires_review")]
                if gated:
                    raise ValueError(f"Remove the mergeCraft CI prerequisite from {', '.join(gated)} first.")
                review_only = [
                    name
                    for name, enabled, config in repos
                    if enabled and config.get("review") and not config.get("workflows")
                ]
                if review_only:
                    raise ValueError(
                        f"{', '.join(review_only)} run only mergeCraft review. Select a CI workflow "
                        "for them or turn them off in Repositories → Configure first."
                    )
                for name, _, config in repos:
                    if config.get("review"):
                        db.execute(
                            "UPDATE repos SET config=? WHERE name=?",
                            (json.dumps({**config, "review": False}), name),
                        )
                        changed.append(name)
            db.execute(
                "INSERT INTO settings VALUES('integrations',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(value),),
            )
        return changed

    def enqueue(
        self,
        repo: str,
        pr: dict,
        config: dict,
        *,
        retry: bool = False,
        hold: str | None = None,
        bot_hold: str | None = None,
        reviewed: tuple[str, str] | None = None,
        require_enabled: bool = False,
        pr_generation: int | None = None,
    ) -> str | None:
        """Queue a run for the PR's current head/base revision.

        Without ``retry`` this is the automatic path: it creates the first run of a
        revision, or re-queues one that the system itself ended (RECOVERABLE) without
        charging the retry budget, at most MAX_RECOVERIES times. ``retry`` is the
        operator path and is charged against the budget. ``hold`` records the first
        run as blocked with that message instead of queueing it (operator approval gate).
        ``bot_hold`` is such a message for a bot-authored PR. Unless the repository's
        stored configuration allows automatic bot runs at this moment, such a PR runs
        only on a revision an operator started: its first run is held, an automatic
        recovery of a never-approved revision becomes a held run, and a retry must name
        the revision the operator ``reviewed`` (head, base) or RevisionChanged is raised.
        ``require_enabled`` makes the repository's enabled flag part of the transaction.
        ``pr_generation`` rejects GitHub snapshots collected before a pause or resume.
        """
        head, base = pr["head"]["sha"], pr["base"]["sha"]
        key = (repo, pr["number"], head, base)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            execution = db.execute(
                "SELECT paused,generation FROM pr_execution WHERE repo=? AND number=?", key[:2]
            ).fetchone()
            if execution and execution["paused"]:
                if retry:
                    raise PullRequestPaused("Resume the pull request before retrying")
                return None
            if pr_generation is not None and pr_generation != (execution["generation"] if execution else 0):
                if retry:
                    raise RevisionChanged("This pull request was paused or resumed; retry again")
                return None
            if db.execute(
                "SELECT 1 FROM runs WHERE repo=? AND pr=? AND state='running' AND end_reason=? LIMIT 1",
                (*key[:2], PR_PAUSED),
            ).fetchone():
                if retry:
                    raise PullRequestPaused("Wait for the paused run to stop before retrying")
                return None
            previous = db.execute(
                "SELECT state,end_reason FROM runs WHERE repo=? AND pr=? AND head=? AND base=? "
                "ORDER BY created DESC,rowid DESC LIMIT 1",
                key,
            ).fetchone()
            if previous and previous["state"] in ACTIVE:
                return None
            # Checked inside the transaction: a poll that listed the repository before it
            # was disabled must not re-queue the run that disabling just cancelled.
            watched = db.execute("SELECT enabled,config FROM repos WHERE name=?", (repo,)).fetchone()
            if require_enabled and (not watched or not watched["enabled"]):
                return None
            if require_enabled and not retry and watched:
                current = json.loads(watched["config"])
                if any(
                    current.get(k, d) != config.get(k, d)
                    for k, d in (("backup_workflow", ""), ("backup_delay_minutes", 10))
                ):
                    return None
            budget = db.execute(
                "SELECT attempts,recoveries,approved,pause_interrupted,resumes FROM revision_attempts "
                "WHERE repo=? AND pr=? AND head=? AND base=?",
                key,
            ).fetchone()
            attempts, recoveries, approved, pause_interrupted, resumes = (
                tuple(budget) if budget else (0, 0, 0, 0, 0)
            )
            resuming = bool(not retry and pause_interrupted)
            # Read here, not by the caller before its slow GitHub request: an operator who
            # just switched automatic bot runs off must not be overtaken by a poll or retry.
            gated = bool(bot_hold) and not (watched and json.loads(watched["config"]).get("run_bot_prs"))
            if gated and retry and reviewed is not None and reviewed != (head, base):
                raise RevisionChanged(
                    "This bot-authored PR changed after this run; review the new revision and retry its own run"
                )
            # The automatic path may start a gated bot PR only on a revision an operator started.
            gated = gated and not retry and not approved
            if gated:
                hold = bot_hold
            recovery = bool(
                not retry
                and previous
                and previous["end_reason"] in RECOVERABLE
                and recoveries < MAX_RECOVERIES
            )
            # An interrupted bot run nobody approved (auto-run before the option was switched
            # off, or by a release that had no gate) is held for approval, not re-run.
            hold_recovery = (recovery or resuming) and gated
            recovery = recovery and not gated
            # ``attempts`` outlives pruned run rows, so a completed revision is never re-run
            # automatically just because its history aged out.
            # A held bot PR starts on its own once the repository opts into automatic bot runs.
            release = bool(
                not retry and hold is None and previous and previous["end_reason"] == "awaiting_approval"
            )
            if (
                (previous or attempts)
                and not retry
                and not (recovery or release or hold_recovery or resuming)
            ):
                return None
            hold = None if (previous and not hold_recovery) or retry else hold
            if retry:
                setting = db.execute("SELECT value FROM settings WHERE key='execution'").fetchone()
                max_retries = (json.loads(setting[0]) if setting else {}).get("max_retries", 2)
                if attempts >= max_retries + 1:
                    raise RetryLimitReached(
                        f"Retry limit reached: {max_retries + 1} attempts per PR head/base revision. "
                        "Change Maximum retries in Execution settings to allow more."
                    )
            config = {
                **config,
                "review_failure_threshold": config.get("review_failure_threshold", "major"),
                "review_policy_version": 1,
                "workflow_overrides": {
                    r["path"]: dict(r)
                    for r in db.execute(
                        "SELECT path,version,content,source_ref FROM workflow_versions WHERE repo=? AND active=1",
                        (repo,),
                    )
                    if r["path"] in config.get("workflows", [])
                },
            }
            # Run numbers are independent of the billed budget: recoveries and held runs
            # take a number without being charged.
            highest = db.execute(
                "SELECT COALESCE(MAX(attempt),0) FROM runs WHERE repo=? AND pr=? AND head=? AND base=?", key
            ).fetchone()[0]
            attempt = max(highest, attempts + recoveries + resumes) + 1  # Stays monotonic after pruning.
            rid, now = uuid.uuid4().hex, time.time()
            db.execute(
                "INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,snapshot,config) VALUES(?,?,?,?,?,?,'queued',?,?,?)",
                (rid, *key, attempt, now, json.dumps(pr), json.dumps(config)),
            )
            if hold:
                db.execute(
                    "UPDATE runs SET state='blocked',message=?,finished=?,end_reason='awaiting_approval' WHERE id=?",
                    (hold, now, rid),
                )
            db.execute("DELETE FROM orphaned_revisions WHERE repo=? AND pr=?", key[:2])
            billed = 0 if recovery or resuming or hold else 1
            db.execute(
                "INSERT INTO revision_attempts(repo,pr,head,base,attempts,recoveries,approved,resumes) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(repo,pr,head,base) DO UPDATE SET "
                "attempts=attempts+excluded.attempts,recoveries=recoveries+excluded.recoveries,"
                "approved=MAX(approved,excluded.approved),resumes=resumes+excluded.resumes,pause_interrupted=0",
                # A retry is an operator starting this exact revision.
                (*key, billed, int(recovery), int(retry), int(resuming)),
            )
            return rid

    def request_cancel(self, rid: str, reason: str, message: str) -> None:
        """Ask an active run to stop and remember why. A queued run is finalized here;
        a running one is finalized by its worker, which keeps the recorded reason."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._request_cancel(db, rid, reason, message)

    def _request_cancel(self, db, rid: str, reason: str, message: str) -> None:
        # A later poll must not overwrite operator intent while a worker is stopping.
        db.execute(
            "UPDATE runs SET cancel=1,end_reason=CASE "
            "WHEN end_reason='operator' OR (end_reason=? AND ?!='operator') THEN end_reason ELSE ? END "
            "WHERE id=? AND state IN ('queued','running')",
            (PR_PAUSED, reason, reason, rid),
        )
        # A queued run is finalized atomically with its cancellation request.
        self._finish(db, rid, "cancelled", message, expected_state="queued")

    def claim(self, execution: dict | None = None) -> dict | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runs r WHERE state='queued' AND cancel=0 AND NOT EXISTS "
                "(SELECT 1 FROM pr_execution p WHERE p.repo=r.repo AND p.number=r.pr AND p.paused=1) ORDER BY created LIMIT 1"
            ).fetchone()
            if not row:
                return None
            result = dict(row)
            config = json.loads(result["config"])
            config.setdefault("review_failure_threshold", "major")
            config.setdefault("review_policy_version", 1)
            if execution is not None:
                config["execution"] = execution
            result.update(state="running", started=time.time(), config=json.dumps(config))
            db.execute(
                "UPDATE runs SET state='running',started=?,config=?,published=0 WHERE id=?",
                (result["started"], result["config"], row["id"]),
            )
            db.execute(
                "INSERT OR IGNORE INTO run_usage(run_id,repo,created) VALUES(?,?,?)",
                (row["id"], row["repo"], row["created"]),
            )
            return result

    def finish(
        self,
        rid: str,
        state: str,
        message: str,
        *,
        expected_state: str | None = None,
        reason: str | None = None,
    ):
        """Finalize an active run. ``reason`` records why it ended (see RECOVERABLE);
        None keeps a reason already stored with a cancellation request."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._finish(db, rid, state, message, expected_state=expected_state, reason=reason)

    @staticmethod
    def _finish(db, rid, state, message, *, expected_state=None, reason=None):
        row = db.execute(
            "SELECT steps,state,end_reason,repo,pr,head,base FROM runs WHERE id=?", (rid,)
        ).fetchone()
        if (
            not row
            or row["state"] not in ACTIVE
            or (expected_state is not None and row["state"] != expected_state)
        ):
            return
        requested = row["end_reason"]
        if requested == PR_PAUSED:
            # A pause that commits first wins over a worker's late result or restart recovery.
            state, message, reason = "cancelled", PR_PAUSED_MESSAGE, PR_PAUSED
            db.execute(
                "UPDATE revision_attempts SET pause_interrupted=1 WHERE repo=? AND pr=? AND head=? AND base=?",
                (row["repo"], row["pr"], row["head"], row["base"]),
            )
        steps = json.loads(row["steps"])
        now = time.time()
        for step in steps:
            if step["state"] in ("queued", "running"):
                # Reports distinguish a check that was cut short from one that never began.
                if step["state"] == "queued":
                    step["never_started"] = True
                step.update(state=state, message=message, finished=now)
        state, message = aggregate(steps, state, message)
        if requested == "operator" and (state == "cancelled" or reason):
            end_reason = "operator"  # A worker stop must not resurrect an operator's cancel.
        elif reason is not None:
            end_reason = reason
        else:
            # A requested cancel only explains a run that actually ended cancelled;
            # one that completed first keeps its real outcome and is not re-queued.
            end_reason = requested if state == "cancelled" else ""
        db.execute(
            "UPDATE runs SET state=?,message=?,steps=?,finished=?,published=0,end_reason=? WHERE id=?",
            (state, message, json.dumps(steps), now, end_reason, rid),
        )
        db.execute(
            """UPDATE run_usage SET state=?,duration_seconds=COALESCE(
            (SELECT MAX(0,finished-started) FROM runs WHERE id=?),0) WHERE run_id=?""",
            (state, rid, rid),
        )
        from localci.timing_analytics import persist_run_timings

        # Analytics must never keep a run from finishing.
        db.execute("SAVEPOINT run_timings")
        try:
            persist_run_timings(db, rid)
        except Exception:
            db.execute("ROLLBACK TO run_timings")
            log.warning("Could not record timings for run %s", rid, exc_info=True)
        db.execute("RELEASE run_timings")

    def reconcile_results(self):
        # Derived result repair; individual historical check outcomes remain intact.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute(
                "SELECT id,state,message,steps,finished FROM runs WHERE state IN ('failure','error','blocked','cancelled')"
            ).fetchall():
                steps = json.loads(row["steps"])
                interrupted = False
                for step in steps:
                    if step["state"] == "running":
                        interrupted = True
                        step.update(
                            state="cancelled" if row["state"] == "cancelled" else "error",
                            message=row["message"] or "Run ended before this check completed",
                            finished=row["finished"],
                        )
                state, message = aggregate(steps, row["state"], row["message"])
                if state != row["state"] or interrupted:
                    db.execute(
                        "UPDATE runs SET state=?,message=?,steps=?,published=0 WHERE id=?",
                        (state, message, json.dumps(steps), row["id"]),
                    )
                    db.execute("UPDATE run_usage SET state=? WHERE run_id=?", (state, row["id"]))

    def settings(self, capacity: dict | None = None) -> dict:
        capacity = capacity or {}
        available_cpus = max(1, int(capacity.get("cpus", 10)) - 2)
        available_memory = max(2, int(capacity.get("memory_gb", 28)) - 4 - capacity.get("job_memory_gb", 0))
        defaults = {
            "max_parallel_runs": 1,
            "cpus_per_run": min(8, available_cpus),
            "memory_gb_per_run": min(24, available_memory),
            "paused": False,
            "max_retries": 2,
        }
        rows = self.rows("SELECT value FROM settings WHERE key='execution'")
        return {**defaults, **(json.loads(rows[0]["value"]) if rows else {})}

    def save_settings(self, value: dict):
        self.execute(
            "INSERT INTO settings VALUES('execution',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value),),
        )

    def auto_merge_settings(self) -> dict:
        """Global auto-merge options; per-repository ones live in each repository's config."""
        rows = self.rows("SELECT value FROM settings WHERE key='auto_merge'")
        return {"interval_seconds": 60, **(json.loads(rows[0]["value"]) if rows else {})}

    def save_auto_merge_settings(self, value: dict):
        self.execute(
            "INSERT INTO settings VALUES('auto_merge',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value),),
        )

    def record_auto_merge_result(self, repo: str, value: dict):
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"auto_merge_result:{repo}", json.dumps(value)),
        )

    def save_github_checks_snapshot(self, repo: str, prs: dict):
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"github_checks:{repo}", json.dumps({"prs": prs, "saved": time.time()})),
        )

    def prune_github_checks_snapshot(self, repo: str, open_numbers: set[int]) -> None:
        key = f"github_checks:{repo}"
        rows = self.rows("SELECT value FROM settings WHERE key=?", (key,))
        if not rows:
            return
        data = json.loads(rows[0]["value"])
        prs = {
            int(number): github
            for number, github in (data.get("prs") or {}).items()
            if int(number) in open_numbers
        }
        if prs:
            data["prs"] = prs
            self.execute(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(data)),
            )
        else:
            self.execute("DELETE FROM settings WHERE key=?", (key,))

    def delete_github_checks_snapshot(self, repo: str) -> None:
        self.execute("DELETE FROM settings WHERE key=?", (f"github_checks:{repo}",))

    def github_checks_snapshots(self) -> dict[str, dict]:
        rows = self.rows("SELECT key,value FROM settings WHERE key LIKE 'github_checks:%'")
        result = {}
        for row in rows:
            repo = row["key"].split(":", 1)[1]
            try:
                result[repo] = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
        return result

    def auto_merge_results(self) -> dict[str, dict]:
        """The last auto-merge pass per repository."""
        return {
            row["key"].split(":", 1)[1]: json.loads(row["value"])
            for row in self.rows("SELECT key,value FROM settings WHERE substr(key,1,18)='auto_merge_result:'")
        }

    def record_editor_audit(self, actor: str, repo: str, action: str, changed: list[str], result: str):
        """Record one editor write, then drop rows older than the retention window.

        ``changed`` is a list of key names and derived reviewer names, never a value.
        Pruning rides on the insert because only the dashboard process writes these
        rows and the worker's own prune pass never reaches it (spec §2).
        """
        now = time.time()
        with self.connect() as db:
            db.execute(
                "INSERT INTO editor_audit(at,actor,repo,action,changed,result) VALUES(?,?,?,?,?,?)",
                (now, actor, repo, action, json.dumps(list(changed)), result),
            )
            db.execute(
                "DELETE FROM editor_audit WHERE at < ?",
                (now - EDITOR_AUDIT_RETENTION_DAYS * 86400,),
            )

    def editor_audit(self, repo: str) -> list[dict]:
        """One repository's editor rows, oldest first."""
        return self.rows("SELECT * FROM editor_audit WHERE repo=? ORDER BY id", (repo,))

    def record_editor_load(self, repo: str, record: dict):
        """Store the last load of one repository; it is replaced, never appended."""
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"editor_load:{repo}", json.dumps(record)),
        )

    def editor_load(self, repo: str) -> dict | None:
        rows = self.rows("SELECT value FROM settings WHERE key=?", (f"editor_load:{repo}",))
        return json.loads(rows[0]["value"]) if rows else None

    def lane_settings(self) -> dict:
        """Global lane options; the lanes themselves live in each repository's config."""
        rows = self.rows("SELECT value FROM settings WHERE key='lanes'")
        return {"interval_seconds": 60, **(json.loads(rows[0]["value"]) if rows else {})}

    def save_lane_settings(self, value: dict):
        """Raises pydantic's ValidationError, and stores nothing, for an out-of-range value."""
        self.execute(
            "INSERT INTO settings VALUES('lanes',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(LaneSettings.model_validate(value).model_dump()),),
        )

    def claim_dependabot_hour(self, repo: str, lane: str, now: float) -> bool:
        """Reserve a scan before contacting GitHub, including across worker restarts."""
        with self.connect() as db:
            return (
                db.execute(
                    """INSERT INTO settings(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                WHERE CAST(settings.value AS REAL) <= ?""",
                    (f"dependabot_scan:{repo}:{lane}", str(now), now - 3600),
                ).rowcount
                == 1
            )

    def record_lane_result(self, repo: str, value: dict):
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"lane_result:{repo}", json.dumps(value)),
        )

    def lane_results(self) -> dict[str, dict]:
        """The last lane pass per repository."""
        return {
            row["key"].split(":", 1)[1]: json.loads(row["value"])
            for row in self.rows("SELECT key,value FROM settings WHERE substr(key,1,12)='lane_result:'")
        }

    def lane_refusals(self, repo: str) -> dict[str, dict]:
        """Retargets GitHub refused, by pull request number, so a refusal is not re-sent
        every pass (see ``LaneEngine.retarget``). A corrupt value reads as no refusals and
        the next save overwrites it, so it cannot stop the repository's lanes."""
        rows = self.rows("SELECT value FROM settings WHERE key=?", (f"lane_refusals:{repo}",))
        try:
            value = json.loads(rows[0]["value"]) if rows else {}
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {number: entry for number, entry in value.items() if isinstance(entry, dict)}

    def save_lane_refusals(self, repo: str, value: dict[str, dict]):
        if not value:
            self.execute("DELETE FROM settings WHERE key=?", (f"lane_refusals:{repo}",))
            return
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"lane_refusals:{repo}", json.dumps(value)),
        )

    def upsert_lane_pr(
        self,
        repo: str,
        number: int,
        *,
        lane: str,
        state: str,
        kind: str = "routed",
        head: str = "",
        base: str = "",
        reason: str = "",
        title: str = "",
        author: str = "",
    ):
        """Record a pull request a lane tracks. An update keeps when it was first recorded,
        its fix attempts, the operator's pending request and its last classification."""
        now = time.time()
        self.execute(
            UPSERT_LANE_PR, (repo, number, lane, kind, state, head, base, reason, title, author, now, now)
        )

    def lane_prs(self, repo: str) -> list[dict]:
        return self.rows("SELECT * FROM lane_prs WHERE repo=? ORDER BY number", (repo,))

    def set_lane_pr_state(self, repo: str, number: int, state: str, reason: str = ""):
        self.execute(
            "UPDATE lane_prs SET state=?,reason=?,updated=? WHERE repo=? AND number=?",
            (state, reason, time.time(), repo, number),
        )

    def lane_attempt_head(self, repo: str, number: int, head: str) -> bool:
        """Whether a lane attempt on this pull request produced ``head``."""
        return bool(
            self.rows(
                "SELECT 1 FROM lane_attempts WHERE repo=? AND number=? AND head_after=? LIMIT 1",
                (repo, number, head),
            )
        )

    def lane_attempt_open(self, repo: str, number: int, since: float) -> bool:
        """Whether a lane attempt on this pull request started at or after ``since`` and
        has not finished: an attempt in flight (see ``LaneEngine.in_flight``)."""
        return bool(
            self.rows(
                """SELECT 1 FROM lane_attempts
                WHERE repo=? AND number=? AND finished IS NULL AND started>=? LIMIT 1""",
                (repo, number, since),
            )
        )

    def lane_merge_requests(self, repo: str) -> dict[str, dict]:
        """Merge requests a lane sent whose outcome it has not read yet, by pull request
        number (see ``LaneEngine.merge_pr``). A corrupt value reads as none."""
        rows = self.rows("SELECT value FROM settings WHERE key=?", (f"lane_merges:{repo}",))
        try:
            value = json.loads(rows[0]["value"]) if rows else {}
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {number: entry for number, entry in value.items() if isinstance(entry, dict)}

    def save_lane_merge_requests(self, repo: str, value: dict[str, dict]):
        if not value:
            self.execute("DELETE FROM settings WHERE key=?", (f"lane_merges:{repo}",))
            return
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"lane_merges:{repo}", json.dumps(value)),
        )

    def reset_lane_pr_attempts(self, repo: str, number: int):
        self.execute("UPDATE lane_prs SET fix_attempts=0 WHERE repo=? AND number=?", (repo, number))

    def request_lane_promotion(self, repo: str, lane: str):
        """Ask the lane engine to promote the lane at its next pass, without waiting for
        the interval. One settings row per lane, so asking twice is one request and the
        engine consuming it cannot drop another lane's."""
        self.execute(
            "INSERT INTO settings VALUES(?,'1') ON CONFLICT(key) DO NOTHING",
            (f"lane_promote_request:{repo}:{lane}",),
        )

    def lane_promotion_requests(self, repo: str) -> set[str]:
        """The ids of the repository's lanes with a pending promote-now request."""
        prefix = f"lane_promote_request:{repo}:"
        rows = self.rows("SELECT key FROM settings WHERE substr(key,1,?)=?", (len(prefix), prefix))
        return {row["key"][len(prefix) :] for row in rows}

    def consume_lane_promotion_request(self, repo: str, lane: str):
        self.execute("DELETE FROM settings WHERE key=?", (f"lane_promote_request:{repo}:{lane}",))

    def lane_promotions(self, repo: str) -> list[dict]:
        return self.rows("SELECT * FROM lane_promotions WHERE repo=? ORDER BY created,rowid", (repo,))

    def add_lane_promotion(
        self,
        repo: str,
        *,
        lane: str,
        branch: str,
        number: int | None,
        head: str,
        state: str,
        included: list[int],
        created: float,
        reason: str = "",
        finished: float | None = None,
    ):
        self.execute(
            INSERT_LANE_PROMOTION,
            (
                uuid.uuid4().hex,
                repo,
                lane,
                branch,
                number,
                head,
                state,
                json.dumps(included),
                reason,
                created,
                finished,
            ),
        )

    def open_lane_promotion(
        self,
        repo: str,
        *,
        lane: str,
        branch: str,
        number: int,
        head: str,
        included: list[int],
        created: float,
        pr_head: str,
        base: str,
        reason: str,
        title: str,
    ):
        """Record an open promotion: its ``lane_promotions`` row and the ``lane_prs`` row
        that tracks its pull request, in one transaction, so neither is stored alone."""
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                INSERT_LANE_PROMOTION,
                (
                    uuid.uuid4().hex,
                    repo,
                    lane,
                    branch,
                    number,
                    head,
                    "open",
                    json.dumps(included),
                    "",
                    created,
                    None,
                ),
            )
            db.execute(
                UPSERT_LANE_PR,
                (repo, number, lane, "promotion", "waiting", pr_head, base, reason, title, "", now, now),
            )

    def clamp_lane_promotions(self, repo: str, lane: str, now: float) -> int:
        """Set the creation time of the lane's promotions recorded in the future (a clock
        that went back) to ``now``, so they hold the next one for one interval at most.
        Returns how many were changed."""
        with self.connect() as db:
            return db.execute(
                "UPDATE lane_promotions SET created=? WHERE repo=? AND lane=? AND created>?",
                (now, repo, lane, now),
            ).rowcount

    def finish_lane_promotion(
        self, promotion_id: str, state: str, reason: str, finished: float, *, paused: bool = False
    ):
        """Record how a promotion ended. ``paused`` marks ``reason`` as why it paused its
        lane: the lane shows such a reason only while it is paused, from its pause reasons."""
        self.execute(
            "UPDATE lane_promotions SET state=?,reason=?,finished=?,paused=? WHERE id=?",
            (state, reason, finished, int(paused), promotion_id),
        )

    def lane_promotion_work(self, repo: str) -> dict[str, dict]:
        """Promotion work the lane engine has started on GitHub and not finished (see
        ``localci.lane_promote.LanePromoter``): ``pending`` snapshot branches by lane,
        ``cleanup`` snapshot branches to delete, ``reset`` staging branches to recreate by
        lane, ``sync`` staging branches to bring level through a pull request by lane,
        ``left`` sync branches my-ci left alone (it cannot prove it made their last commit)
        by branch, until they are gone. A corrupt value reads as no work; a value stored
        before a part existed reads with that part empty."""
        rows = self.rows("SELECT value FROM settings WHERE key=?", (f"lane_promotion_work:{repo}",))
        try:
            value = json.loads(rows[0]["value"]) if rows else {}
        except ValueError:
            value = {}
        if not isinstance(value, dict):
            value = {}
        return {
            part: {key: entry for key, entry in (value.get(part) or {}).items() if isinstance(entry, dict)}
            if isinstance(value.get(part), dict)
            else {}
            for part in ("pending", "cleanup", "reset", "sync", "left")
        }

    def pause_lane(self, repo: str, lane: str, reason: str = "") -> bool:
        """Set ``paused`` on one lane of the repository's stored config, changing nothing
        else, and keep why and when (``lane_pause_reasons``); a lane already paused keeps
        the reason it was paused for. Reports whether the stored config reads back with the
        lane paused. With :meth:`resume_lane` the only writer of ``paused``: a whole-config
        save keeps the stored value (``persist_repo_config``)."""
        return self._set_lane_paused(repo, lane, True, reason)

    def resume_lane(self, repo: str, lane: str) -> bool:
        """Lift a lane's pause and drop its reason, changing nothing else in the stored
        config. Returns whether the lane exists and reads back unpaused."""
        return self._set_lane_paused(repo, lane, False, "")

    def _set_lane_paused(self, repo: str, lane: str, paused: bool, reason: str) -> bool:
        # Read, change and write in one write transaction, so a config save that commits
        # meanwhile is neither lost nor able to lose this flag.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT config FROM repos WHERE name=?", (repo,)).fetchone()
            try:
                config = json.loads(row["config"]) if row else None
            except ValueError:
                config = None
            lanes = config.get("lanes") if isinstance(config, dict) else None
            for value in lanes if isinstance(lanes, list) else []:
                if isinstance(value, dict) and value.get("id") == lane:
                    was_paused = value.get("paused") is True
                    value["paused"] = paused
                    db.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), repo))
                    pauses = lane_pauses(db, repo)
                    if not paused:
                        pauses.pop(lane, None)
                    elif not (was_paused and lane in pauses):
                        pauses[lane] = {"reason": reason, "at": time.time()}
                    save_lane_pauses(db, repo, pauses)
        try:
            saved = repo_lanes(json.loads(self.repo(repo)["config"]))
        except (KeyError, ValueError):
            return False
        return any(value["id"] == lane and value["paused"] is paused for value in saved)

    def lane_pause_reasons(self, repo: str) -> dict[str, dict]:
        """Why and when each paused lane of the repository was paused, by lane id:
        ``{"reason": str, "at": float}``."""
        with self.connect(write=False) as db:
            return lane_pauses(db, repo)

    def save_lane_promotion_work(self, repo: str, value: dict[str, dict]):
        if not any(value.values()):
            self.execute("DELETE FROM settings WHERE key=?", (f"lane_promotion_work:{repo}",))
            return
        self.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"lane_promotion_work:{repo}", json.dumps(value)),
        )

    def set_lane_pr_request(
        self, repo: str, number: int, lane: str, request: str, states: tuple[str, ...]
    ) -> bool:
        """Record the operator's request (``retry`` or ``release``) on a routed pull request
        of ``lane`` whose state is one of ``states``, in one statement so a pass that moves
        it meanwhile is not overwritten. Returns whether a row took the request. Only the
        request changes; the worker applies it at the lane's next pass."""
        marks = ",".join("?" * len(states))
        with self.connect() as db:
            cursor = db.execute(
                f"""UPDATE lane_prs SET request=?,updated=?
                WHERE repo=? AND number=? AND lane=? AND kind='routed' AND state IN ({marks})""",
                (request, time.time(), repo, number, lane, *states),
            )
            return cursor.rowcount > 0

    def apply_lane_pr_request(
        self, repo: str, number: int, request: str, state: str, reason: str, *, attempts: bool
    ):
        """The worker's side of an operator request: the new state and reason, the request
        cleared, and with ``attempts`` the fix attempts reset. Applied only while the row
        still carries that request."""
        reset = ",fix_attempts=0" if attempts else ""
        self.execute(
            f"UPDATE lane_prs SET state=?,reason=?,request=''{reset},updated=? WHERE repo=? AND number=? AND request=?",
            (state, reason, time.time(), repo, number, request),
        )

    def clear_lane_pr_request(self, repo: str, number: int, request: str):
        """Drop a request that no longer fits the row, unless another one replaced it."""
        self.execute(
            "UPDATE lane_prs SET request='' WHERE repo=? AND number=? AND request=?", (repo, number, request)
        )

    def lane_attempts(self, repo: str) -> list[dict]:
        """Every attempt on the repository's lane pull requests, oldest first."""
        return self.rows("SELECT * FROM lane_attempts WHERE repo=? ORDER BY started,id", (repo,))

    def reserve_lane_attempt(
        self, attempt: str, repo: str, number: int, lane: dict, kind: str, head: str, klass: str, checks: str
    ) -> bool:
        """Serialize daily admission and the durable charge, including other workers."""
        ceiling = Decimal(str(lane["fix"]["max_usd_per_attempt"]))
        daily = Decimal(str(lane["fix"]["daily_usd"]))
        if not ceiling.is_finite() or not daily.is_finite() or ceiling <= 0:
            return False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            rows = db.execute(
                "SELECT cost_usd FROM lane_attempts WHERE repo=? AND lane=? AND started>=?",
                (repo, lane["id"], now // 86400 * 86400),
            )
            # Convert individual dollar amounts before summing to avoid SQLite REAL drift.
            if sum((Decimal(str(row[0])) for row in rows), ceiling) > daily:
                return False
            return (
                db.execute(
                    """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,klass,checks,outcome,cost_usd,started)
                VALUES(?,?,?,?,?,?,?,?,'running',?,?) ON CONFLICT(id) DO NOTHING""",
                    (attempt, repo, number, lane["id"], kind, head, klass, checks, float(ceiling), now),
                ).rowcount
                == 1
            )

    def finish_lane_attempt(
        self,
        attempt: str,
        outcome: str,
        summary: str,
        head: str,
        number: int | None,
        charge: float | None,
        *,
        expired: bool = False,
    ) -> bool:
        """Only one completion or recovery wins. Unknown usage keeps the reservation."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                """UPDATE lane_attempts SET outcome=?,summary=?,
                head_after=CASE WHEN ?!='' OR ?='head-moved' THEN ? ELSE head_after END,
                cost_usd=CASE WHEN ? BETWEEN 0 AND cost_usd THEN ? ELSE cost_usd END,
                finished=?,number=COALESCE(?,number)
                WHERE id=? AND outcome='running' AND finished IS NULL""",
                (outcome, summary, head, outcome, head, charge, charge, time.time(), number, attempt),
            ).rowcount
            if changed and expired:
                db.execute(
                    """UPDATE lane_prs SET fix_attempts=fix_attempts+1 WHERE (repo,number) IN
                    (SELECT repo,number FROM lane_attempts WHERE id=? AND kind='fix')""",
                    (attempt,),
                )
            return bool(changed)

    def lane_spent_since(self, repo: str, lane: str, since: float) -> float:
        """What the lane's attempts started at or after ``since`` were charged, in dollars:
        the daily fix budget's measure (``LaneEngine.fix_held``) and the Lanes screen's."""
        rows = self.rows(
            "SELECT COALESCE(SUM(cost_usd),0) AS spent FROM lane_attempts WHERE repo=? AND lane=? AND started>=?",
            (repo, lane, since),
        )
        return float(rows[0]["spent"])

    def lane_attempt(self, attempt_id: str) -> dict | None:
        rows = self.rows("SELECT * FROM lane_attempts WHERE id=?", (attempt_id,))
        return rows[0] if rows else None

    def save_workflow(self, repo: str, path: str, content: str, source_ref: str) -> int:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM workflow_versions WHERE repo=? AND path=?",
                (repo, path),
            ).fetchone()[0]
            db.execute("UPDATE workflow_versions SET active=0 WHERE repo=? AND path=?", (repo, path))
            db.execute(
                "INSERT INTO workflow_versions VALUES(?,?,?,?,?,?,1)",
                (repo, path, version, content, source_ref, time.time()),
            )
            return version

    def usage_sample(self, rid: str, timestamp: float, cpu_percent: float, memory: int, interval: float):
        with self._telemetry() as db:
            db.execute("INSERT INTO resource_samples VALUES(?,?,?,?)", (rid, timestamp, cpu_percent, memory))
            db.execute(
                """UPDATE run_usage SET cpu_seconds=cpu_seconds+?,peak_memory_bytes=MAX(peak_memory_bytes,?),
                samples=samples+1,last_sample=? WHERE run_id=?""",
                (max(0, cpu_percent) * max(0, interval) / 100, memory, timestamp, rid),
            )

    def cancel_stale(self, repo: str, prs: list[dict], *, pr_generations: dict[int, int] | None = None):
        current = {p["number"]: p for p in prs}
        active = self.rows(
            """SELECT r.id,r.pr,r.head,r.base,r.state,COALESCE(p.generation,0) AS generation
            FROM runs r LEFT JOIN pr_execution p ON p.repo=r.repo AND p.number=r.pr
            WHERE r.repo=? AND r.state IN ('queued','running')""",
            (repo,),
        )
        active_ids = {run["id"] for run in active}
        self._missing_pr_observations.intersection_update(active_ids)
        for run in active:
            if pr_generations is not None and pr_generations.get(run["pr"], 0) != run["generation"]:
                continue
            pr = current.get(run["pr"])
            if not pr:
                # Pagination can omit an open PR when another PR closes between pages.
                # Cancel only after a second complete poll also fails to observe it.
                if run["id"] not in self._missing_pr_observations:
                    self._missing_pr_observations.add(run["id"])
                    continue
            else:
                self._missing_pr_observations.discard(run["id"])
            if not pr or pr["draft"] or (pr["head"]["sha"], pr["base"]["sha"]) != (run["head"], run["base"]):
                self.request_cancel(run["id"], "pr_inactive", "PR changed, closed, or became a draft")

    def backup(self, destination: Path):
        with self.connect(write=False) as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target)
