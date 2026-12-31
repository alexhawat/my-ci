"""A small, redacted record of each failure that outlives the run it came from.

The execution worker is the only writer. Every text here came from CI output, check names or
an agent's summary, which a pull request's author controls: it is stored and shown as data.
"""

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from localci.log_context import log_context
from localci.review_evidence import SEVERITY_RANK, primary_evidence, read_json
from localci.runner import sanitize
from localci.store import FAILURE_DELETE, FAILURE_MEMORY_DAYS, HISTORY_SECONDS

log = logging.getLogger(__name__)

SETTING = "LOCALCI_FAILURE_MEMORY_DAYS"
SWEEP = 50  # Runs and lane attempts read at a time.
# How long one pass goes on reading while what it reads is old enough to be deleted.
DRAIN_SECONDS = 20

# Raise the version whenever the patterns, the placeholders or the hash input change.
SIGNATURE_VERSION = 1
EXCERPT_BYTES = 2000
ANCHORS = 12
ANCHOR_CHARS = 200
FALLBACK_ANCHORS = 5
RUN_RECORDS = 20
NAME_CHARS = 200
CHECK_NAMES = 50
SUMMARY_BYTES = 600
FINGERPRINTS = 100

# A line that matches one of these says what went wrong.
ERROR_LINES = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"error\b",
        r"exception\b",
        r"\bfailed\b",
        r"\bassert",
        r"\bpanic",
        r"\bfatal\b",
        r"\bexit(?:ed)?(?: with)? ?(?:code|status)\b\W*[1-9]",
    )
)
_UNIT = r"(?:ms|µs|us|ns|s|m|h|secs?|seconds?|mins?|minutes?|hours?)"
# Applied in this order to the lower-cased line.
PLACEHOLDERS = tuple(
    (re.compile(pattern), placeholder)
    for pattern, placeholder in (
        # Temporary directories, with everything below them.
        (
            r"(?<![\w.-])/(?:(?:private/)?(?:tmp|var/tmp|var/folders)|(?:[^\s/:'\"]+/)+_temp)/[^\s:'\",;)\]>]*",
            "<tmp>",
        ),
        (
            r"\d{4}-\d\d-\d\d(?:[t ]\d\d:\d\d(?::\d\d)?(?:[.,]\d+)?(?:z|[+-]\d\d:?\d\d)?)?(?!\d)"
            r"|(?<![\w:])\d\d:\d\d:\d\d(?:[.,]\d+)?(?![\w:])",
            "<time>",
        ),
        (r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<uuid>"),
        # A run of digits alone is a number, whatever its length.
        (r"\b(?:0x[0-9a-f]+|(?=\d*[a-f])[0-9a-f]{7,})\b", "<hex>"),
        (r"\bline \d+\b", "line <n>"),
        (rf"(?<![\w.])(?:\d+(?:\.\d+)? ?{_UNIT}(?![a-z]))+(?!\w)", "<duration>"),
        (r"(?<![\w.])\d+(?:\.\d+)*(?!\w)", "<num>"),
    )
)
# What the lane evidence says in place of a job log that could not be read.
NO_LOG = ("no log:", "log could not be read", "log no longer available")
LOG_CUT = "[earlier output cut]\n"


def retention_days() -> int:
    """How long records are kept; ``0`` turns the memory off."""
    value = os.environ.get(SETTING, str(FAILURE_MEMORY_DAYS))
    if re.fullmatch(r"[0-9]{1,4}", value) and (int(value) == 0 or 30 <= int(value) <= 1095):
        return int(value)
    raise ValueError(f"invalid {SETTING}: expected 0 or a whole number of days from 30 to 1095")


# ---------------------------------------------------------------- signature


def normalize_line(line: str) -> str:
    """The line without what changes from one occurrence of a failure to the next."""
    line = line.lower()
    for pattern, placeholder in PLACEHOLDERS:
        line = pattern.sub(placeholder, line)
    return " ".join(line.split())


def anchor_lines(text: str) -> list[str]:
    """The first lines that look like an error, else the last few that are not empty."""
    lines = [line for line in text.splitlines() if line.strip()]
    found = [line for line in lines if any(pattern.search(line) for pattern in ERROR_LINES)]
    return [line[:ANCHOR_CHARS] for line in (found[:ANCHORS] or lines[-FALLBACK_ANCHORS:])]


def signature(scope: str, anchors: list[str]) -> str:
    """The name of a failure: where it happened and its normalized error lines."""
    value = json.dumps([SIGNATURE_VERSION, scope, anchors])
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def failure_signature(scope: str, text: str) -> tuple[str, list[str]]:
    """The signature of ``text`` at ``scope`` and the normalized anchors it was made of."""
    anchors = [normalize_line(line)[:ANCHOR_CHARS] for line in anchor_lines(text)]
    return signature(scope, anchors), anchors


# ---------------------------------------------------------------- records


def _last_bytes(text: str, limit: int) -> str:
    return text.encode(errors="replace")[-limit:].decode(errors="ignore")


def _name(value: object, secrets: list[str]) -> str:
    return " ".join(sanitize(str(value or ""), secrets).split())[:NAME_CHARS]


def _record(scope: str, text: str, excerpt: str, seen: float, **fields) -> dict:
    name, anchors = failure_signature(scope, text)
    return {
        **fields,
        "signature": name,
        "signature_version": SIGNATURE_VERSION,
        "scope": scope,
        "anchors": "\n".join(anchors),
        "excerpt": excerpt,
        "created": seen,
        "last_seen": seen,
    }


def run_records(run: dict, reports: dict, secrets: list[str]) -> list[dict]:
    """One record per failing step of a failed run, or one from its message when no step
    failed. ``reports`` is ``Controller.reports(run)``, the only source of the run's text."""
    head_repo = ((json.loads(run["snapshot"]).get("head") or {}).get("repo") or {}).get("full_name") or ""
    fields = {
        "repo": run["repo"],
        "source": "run",
        "pr": run["pr"],
        "head": run["head"],
        "run_id": run["id"],
        "same_repo": int(head_repo.casefold() == run["repo"].casefold()),
    }

    def record(names: list[str], text: str) -> dict:
        # Redacted as a whole, then cut: a value may be split over the lines of a step.
        text = sanitize(text, secrets)
        workflow, job, step = names
        return _record(
            " / ".join(filter(None, names)),
            text,
            _last_bytes(text, EXCERPT_BYTES),
            run["finished"],
            **fields,
            workflow=workflow,
            job=job,
            step=step,
        )

    found: dict[str, dict] = {}
    for job in (reports.get("ci") or {}).get("jobs") or []:
        for check in job["checks"]:
            if check["state"] == "failure" and len(found) < RUN_RECORDS:
                names = [_name(value, secrets) for value in (job["workflow"], job["name"], check["name"])]
                made = record(names, "\n".join(check["diagnostics"]))
                found.setdefault(made["signature"], made)
    return list(found.values()) or [record(["", "", ""], run["message"] or f"run {run['state']}")]


def attempt_record(attempt: dict, secrets: list[str], seen: float, logs: tuple[str, ...] = ()) -> dict:
    """The record of a lane attempt, with the ends of its failing jobs' ``logs`` when they
    are at hand. A lane only takes pull requests of its own repository."""
    checks = sorted({_name(name, secrets) for name in json.loads(attempt["checks"])})[:CHECK_NAMES]
    logs = tuple(sanitize(text, secrets) for text in logs)
    # Each job has its share of the excerpt; one byte is the line break after it.
    share = EXCERPT_BYTES // len(logs) - 1 if logs else 0
    return _record(
        f"{attempt['klass']}: {', '.join(checks)}",
        "\n".join(logs),
        "\n".join(_last_bytes(text, share) for text in logs),
        seen,
        repo=attempt["repo"],
        source="lane",
        pr=attempt["number"],
        head=attempt["head_before"],
        attempt_id=attempt["id"],
        klass=attempt["klass"],
        checks=json.dumps(checks),
        same_repo=1,
    )


def attach_lane_excerpt(
    store, attempt_id: str, evidence: dict, *, secrets: list[str], now: float | None = None
):
    """Record a fix attempt while the failing jobs' logs are on the host: they are not kept.
    The attempt is marked as captured, so the sweep does not count it again when it ends."""
    attempt = store.lane_attempt(attempt_id)
    if attempt is None:
        return
    now = time.time() if now is None else now
    logs = []
    for check in evidence["checks"]:
        text = check["log"]
        if text.startswith(LOG_CUT):
            # The first line was cut, so a value at its start may no longer be recognised.
            text = text.removeprefix(LOG_CUT).partition("\n")[2]
        if text.strip() and not text.startswith(NO_LOG):
            logs.append(text)
    record = attempt_record(attempt, secrets, now, tuple(logs))
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.add_failure_records(db, [record])
        store.mark_failure_captured(db, "attempt", attempt_id, now)


def review_summary(directory: Path, secrets: list[str]) -> dict:
    """The verdict, counts and fingerprints of the review in ``directory``. Only values of a
    known form are kept, so no text of a finding is. Raises when there is no readable report."""
    findings, _ = primary_evidence(directory)
    try:
        packet = read_json(directory / "mergecraft-evidence.json", 10_000_000)
    except (ValueError, OSError):
        packet = None
    verdict = str((packet if isinstance(packet, dict) else {}).get("agent_terminal_verdict") or "")
    severities = Counter(
        severity if severity in SEVERITY_RANK else "unknown"
        for severity in (str(item.get("severity")).casefold() for item in findings)
    )
    fingerprints = [str(item.get("fingerprint")) for item in findings]
    return {
        "verdict": sanitize(verdict, secrets) if re.fullmatch(r"[A-Za-z_-]{1,40}", verdict) else "",
        "finding_count": len(findings),
        "severities": json.dumps(severities, sort_keys=True),
        "fingerprints": json.dumps(
            [value for value in fingerprints if re.fullmatch(r"[0-9a-f]{16,128}", value)][:FINGERPRINTS]
        ),
    }


# ---------------------------------------------------------------- what fixed it


def resolve(store, now: float, redaction: Callable[[str], list[str]]):
    """Mark the records whose pull request has since gone green, from stored rows only."""
    fixes = _run_fixes(store)
    # A fix of the staging branch gets its pull request's number only when it is pushed.
    store.execute(
        """UPDATE OR IGNORE failure_records SET pr=(SELECT number FROM lane_attempts WHERE id=attempt_id)
        WHERE id IN (SELECT f.id FROM lane_attempts AS a CROSS JOIN failure_records AS f
            ON f.repo=a.repo AND f.pr=0 AND f.source='lane' AND f.attempt_id=a.id
            WHERE a.kind='base-fix' AND a.number>0)"""
    )
    for record in store.rows(
        # From the pull requests to their records: a record's own columns are not indexed.
        """SELECT f.id,f.repo,f.pr,f.head,p.head AS green FROM lane_prs AS p CROSS JOIN failure_records AS f
        ON f.repo=p.repo AND f.pr=p.number
        WHERE p.state IN ('green','merged') AND p.head!='' AND f.source='lane' AND f.outcome='unresolved'"""
    ):
        attempts = store.rows(
            "SELECT * FROM lane_attempts WHERE repo=? AND number=? AND outcome!='retry' ORDER BY started,rowid",
            (record["repo"], record["pr"]),
        )
        fix = lane_fix(record["head"], record["green"], attempts)
        if fix:
            summary = _fix_summary(fix.pop("summary"), record["repo"], redaction)
            fixes.append({"id": record["id"], **fix, "summary": summary, "resolved": now})
    if fixes:
        store.resolve_failure_records(fixes)


def _run_fixes(store) -> list[dict]:
    """The first green run after each failure decides: the same head means a re-run."""
    return [
        {
            "id": row["id"],
            "kind": "rerun" if row["green"] == row["head"] else "push",
            "ref": row["run_id"],
            "commit": "" if row["green"] == row["head"] else row["green"],
            "summary": "",
            "resolved": row["finished"],
        }
        for row in store.rows(
            """SELECT f.id,f.head,r.id AS run_id,r.head AS green,r.finished
            FROM (SELECT DISTINCT repo,pr FROM runs WHERE state='success') AS g
            CROSS JOIN failure_records AS f ON f.repo=g.repo AND f.pr=g.pr
            JOIN runs AS r ON r.id=(SELECT id FROM runs WHERE repo=f.repo AND pr=f.pr AND state='success'
                AND finished>f.last_seen ORDER BY finished,rowid LIMIT 1)
            WHERE f.source='run' AND f.outcome='unresolved'"""
        )
    ]


def lane_fix(head: str, green: str, attempts: list[dict]) -> dict | None:
    """What turned a lane pull request that failed at ``head`` green at ``green``."""
    if green == head:
        # Only a re-run that nothing else followed can have fixed the same head.
        last = next((item for item in reversed(attempts) if item["head_before"] == head), None)
        if last and last["kind"] == "rerun" and last["outcome"] != "error":
            return {"kind": "rerun", "ref": last["id"], "commit": "", "summary": ""}
        return None
    made = [item for item in attempts if item["head_after"] == green]
    for kind, kinds in (("agent-fix", ("fix", "base-fix")), ("update", ("update",))):
        for item in made:
            if item["kind"] in kinds:
                summary = item["summary"] if kind == "agent-fix" else ""
                return {"kind": kind, "ref": item["id"], "commit": green, "summary": summary}
    return {"kind": "push", "ref": green, "commit": green, "summary": ""}


def _fix_summary(text: str, repo: str, redaction: Callable[[str], list[str]]) -> str:
    if not text:
        return ""
    try:
        clean = sanitize(text, redaction(repo))
    except Exception as exc:
        log.warning(
            "No fix summary for a failure record (%s)",
            type(exc).__name__,
            extra=log_context("failure-memory", repo=repo),
        )
        return ""
    return clean.encode(errors="replace")[:SUMMARY_BYTES].decode(errors="ignore")


# ---------------------------------------------------------------- the operator's delete


def request_delete(store, repo: str):
    """Ask the worker, the only writer of records, to delete those of ``repo``."""
    store.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,'1')", (FAILURE_DELETE + repo,))


def apply_deletes(store):
    for row in store.rows(
        "SELECT key FROM settings WHERE substr(key,1,?)=?", (len(FAILURE_DELETE), FAILURE_DELETE)
    ):
        repo = row["key"].removeprefix(FAILURE_DELETE)
        count = store.purge_failure_records(repo)
        log.info("Deleted %s failure records", count, extra=log_context("failure-memory", repo=repo))


# ---------------------------------------------------------------- the sweep


def capture(controller, now: float) -> int:
    """Record the finished runs and lane attempts not read yet, before the prune can delete
    them, then what fixed the earlier ones. Returns how many sources were read. One that
    cannot be read is marked with the kind of error and logged once; its text is in neither.
    The operator's deletes come first, and also apply when the memory is off.

    A pass reads one batch, and goes on for ``DRAIN_SECONDS`` while there are sources that
    have reached the prune's age. The prune leaves those that are still unread."""
    store = controller.store
    apply_deletes(store)
    if not controller.failure_memory_days:
        return 0
    deadline, count = time.monotonic() + DRAIN_SECONDS, 0
    while sources := _unread(store):
        for kind, row in sources:
            _read(controller, kind, row, now)
        count += len(sources)
        if sources[-1][1]["finished"] >= now - HISTORY_SECONDS or time.monotonic() >= deadline:
            break
    resolve(store, now, controller.redaction)
    return count


def _unread(store) -> list[tuple[str, dict]]:
    """The oldest finished runs and lane attempts that were not read yet."""
    sources = [
        *(("run", run) for run in store.uncaptured_runs(SWEEP)),
        *(("attempt", attempt) for attempt in store.uncaptured_attempts(SWEEP)),
    ]
    return sorted(sources, key=lambda source: source[1]["finished"])[:SWEEP]


def _read(controller, kind: str, row: dict, now: float):
    store = controller.store
    try:
        if kind == "run":
            records, summary, note = _read_run(controller, row)
        else:
            secrets = controller.redaction(row["repo"])
            records, summary, note = [attempt_record(row, secrets, row["finished"])], None, ""
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            store.add_failure_records(db, records)
            if summary:
                store.add_review_summary(db, summary)
            store.mark_failure_captured(db, kind, row["id"], now, note)
    except Exception as exc:
        note = type(exc).__name__
        with store.connect() as db:
            store.mark_failure_captured(db, kind, row["id"], now, note)
    if note:
        log.warning(
            "The failure memory could not read all of %s %s (%s)",
            kind,
            row["id"],
            note,
            extra=log_context("failure-memory", repo=row["repo"]),
        )


def _read_run(controller, run: dict) -> tuple[list[dict], dict | None, str]:
    secrets = controller.redaction(run["repo"])
    records = []
    if run["state"] in ("failure", "error"):
        records = run_records(run, controller.reports(run), secrets)
    review = next((step for step in json.loads(run["steps"]) if step["name"] == "mergeCraft"), None)
    if review is None or review["state"] == "skipped" or review.get("never_started"):
        return records, None, ""
    directory = controller.root / "artifacts" / run["id"]
    # Blocked is a review without a credential, which never ran, and also an inconclusive one,
    # which may have a report. The runner writes this file as soon as the container has ended.
    if review["state"] == "blocked" and not (directory / "mergecraft-runtime.json").is_file():
        return records, None, ""
    try:
        summary = review_summary(directory, secrets)
    except (ValueError, TypeError, OSError) as exc:
        return records, None, f"review: {type(exc).__name__}"
    fields = {name: run[name] for name in ("repo", "pr", "head")}
    return records, {**summary, **fields, "run_id": run["id"], "created": run["finished"]}, ""
