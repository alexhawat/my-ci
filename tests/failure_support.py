"""Shared fixtures of the failure memory tests: synthetic runs, lane attempts and reviews.

Every text is made up and every credential is an unmistakable fixture value. Nothing here
reaches the network, starts Docker or reads a token file.
"""

import importlib.util
import json

from localci.controller import Controller

REPO = "o/r"
DAY = 86400.0
NOW = 1_796_600_000.0
SECRET = "fixture-only/Value+4242=never&real"
ERROR = "E   AssertionError: expected 3 rows, got 2"


def sha(char: str) -> str:
    return char * 40


def memory():
    """The module under test; its absence is a failed assertion, not an import error."""
    assert importlib.util.find_spec("localci.failure_memory"), "my-ci keeps no failure memory"
    from localci import failure_memory

    return failure_memory


def has_tables(store) -> bool:
    return bool(store.rows("SELECT 1 AS found FROM sqlite_master WHERE name='failure_records'"))


def make_controller(tmp_path, *, days: int = 365, secrets: dict[str, str] | None = None) -> Controller:
    controller = Controller(tmp_path)
    controller.github.token_path = tmp_path / "no-token"
    controller.failure_memory_days = days
    for name, value in (secrets or {}).items():
        controller.store.execute(
            "INSERT INTO secrets VALUES(?,?,?)",
            (REPO, f"ci:{name}", controller.cipher.encrypt(value.encode()).decode()),
        )
    return controller


def step_events(job: str, step: str, output: list[str], *, failed: bool = True, finished: bool = True):
    """act's own lines for one step, as the event index stores them."""
    mark = "❌  Failure" if failed else "✅  Success"
    result = "failed" if failed else "succeeded"
    lines = [f"⭐ Run Main {step}", *(f"| {line}" for line in output), f"{mark} - Main {step} [1.2s]"]
    return [(job, line) for line in [*lines, *([f"🏁  Job {result}"] if finished else [])]]


def add_run(
    store,
    rid: str,
    *,
    state: str = "failure",
    pr: int = 7,
    repo: str = REPO,
    head: str = sha("a"),
    attempt: int = 1,
    finished: float = NOW,
    message: str = "ci.yml: failure (act exited 1)",
    events=(),
    review: dict | None = None,
    head_repo: str | None = None,
):
    steps = [{"name": "ci.yml", "state": state if state != "cancelled" else "cancelled", "message": message}]
    if review is not None:
        steps.append({"name": "mergeCraft", "message": "", **review})
    snapshot = {"number": pr, "head": {"sha": head, "repo": {"full_name": head_repo or repo}}}
    config = {"workflows": [".github/workflows/ci.yml"], "review": review is not None}
    store.execute(
        """INSERT INTO runs(id,repo,pr,head,base,attempt,state,created,started,finished,snapshot,config,steps,message)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            rid,
            repo,
            pr,
            head,
            sha("b"),
            attempt,
            state,
            finished - 60,
            finished - 50,
            finished,
            json.dumps(snapshot),
            json.dumps(config),
            json.dumps(steps),
            message,
        ),
    )
    store.append_events([(rid, finished - 40, "ci.yml", job, "info", text) for job, text in events])


def add_attempt(
    store,
    attempt: str,
    *,
    number: int = 9,
    kind: str = "fix",
    klass: str = "own",
    checks=("lint",),
    head: str = sha("a"),
    head_after: str = "",
    outcome: str = "pushed",
    summary: str = "Sort the imports",
    finished: float | None = NOW,
    started: float | None = None,
):
    store.execute(
        """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,klass,checks,summary,
        outcome,started,finished) VALUES(?,?,?,'deps',?,?,?,?,?,?,?,?,?)""",
        (
            attempt,
            REPO,
            number,
            kind,
            head,
            head_after,
            klass,
            json.dumps(list(checks)),
            summary,
            outcome,
            started if started is not None else (finished or NOW) - 30,
            finished,
        ),
    )


def set_lane_pr(store, number: int, state: str, head: str, *, kind: str = "routed"):
    store.upsert_lane_pr(REPO, number, lane="deps", kind=kind, state=state, head=head, base="dep_test")


def add_record(store, **fields) -> int:
    """A stored failure record, written directly: what an earlier sweep left."""
    assert has_tables(store), "the database has no failure_records table"
    values = {
        "repo": REPO,
        "source": "run",
        "pr": 7,
        "head": sha("a"),
        "signature": "0" * 16,
        "signature_version": 1,
        "excerpt": "example",
        "last_seen": NOW,
        **fields,
    }
    values.setdefault("created", values["last_seen"])
    columns = ",".join(values)
    marks = ",".join("?" * len(values))
    with store.connect() as db:
        return db.execute(
            f"INSERT INTO failure_records({columns}) VALUES({marks})", tuple(values.values())
        ).lastrowid


def records(store, **where) -> list[dict]:
    assert has_tables(store), "the database has no failure_records table"
    clause = " AND ".join(f"{name}=?" for name in where) or "1"
    return store.rows(f"SELECT * FROM failure_records WHERE {clause} ORDER BY id", tuple(where.values()))


def record(store, **where) -> dict:
    [row] = records(store, **where)
    return row


def write_review(root, rid: str, findings: list, *, verdict: str | None = "request_changes"):
    directory = root / "artifacts" / rid
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "mergecraft.json").write_text(json.dumps({"findings": findings}))
    if verdict is not None:
        (directory / "mergecraft-evidence.json").write_text(json.dumps({"agent_terminal_verdict": verdict}))
    return directory


def search_module():
    """The search under test; its absence is a failed assertion, not an import error."""
    assert importlib.util.find_spec("localci.failure_search"), "my-ci cannot search its failure records"
    from localci import failure_search

    return failure_search


def add_failure(store, text: str = ERROR, *, names=("ci.yml", "test", "pytest"), **fields) -> int:
    """A stored record of ``text`` failing at ``names``, with the signature capture gives it."""
    scope = " / ".join(names)
    signature, anchors = memory().failure_signature(scope, text)
    workflow, job, step = names
    return add_record(
        store,
        **{
            "workflow": workflow,
            "job": job,
            "step": step,
            "scope": scope,
            "signature": signature,
            "anchors": "\n".join(anchors),
            "excerpt": text,
            "same_repo": 1,
            **fields,
        },
    )


def resolved(kind: str = "push", **fields) -> dict:
    """The columns of a record that something fixed."""
    return {
        "outcome": "resolved",
        "fix_kind": kind,
        "fix_ref": sha("9"),
        "fix_commit": sha("9"),
        "resolved": NOW + 60,
        **fields,
    }


def drop_index(store):
    """The database as a SQLite build without FTS5 leaves it."""
    with store.connect() as db:
        for name in ("insert", "delete", "update"):
            db.execute(f"DROP TRIGGER failure_records_fts_{name}")
        db.execute("DROP TABLE failure_records_fts")
        db.execute("INSERT OR REPLACE INTO settings VALUES('failure_memory_index','unavailable')")
