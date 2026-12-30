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
from collections.abc import Callable

from localci.log_context import log_context
from localci.runner import sanitize
from localci.store import FAILURE_MEMORY_DAYS

log = logging.getLogger(__name__)

SETTING = "LOCALCI_FAILURE_MEMORY_DAYS"
SWEEP = 50  # Runs and lane attempts read per pass.

# Raise the version whenever the patterns, the placeholders or the hash input change.
SIGNATURE_VERSION = 1
EXCERPT_BYTES = 2000
ANCHORS = 12
ANCHOR_CHARS = 200
FALLBACK_ANCHORS = 5
RUN_RECORDS = 20
NAME_CHARS = 200
CHECK_NAMES = 50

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


# ---------------------------------------------------------------- the sweep


def capture(controller, now: float) -> int:
    """Record the finished runs and lane attempts not read yet, before the prune can delete
    them, and return how many were read. A source that cannot be read is marked with the
    kind of error and logged once; its text is in neither."""
    if not controller.failure_memory_days:
        return 0
    store = controller.store
    sources: list[tuple[str, dict, Callable]] = [
        *(("run", run, _capture_run) for run in store.uncaptured_runs(SWEEP)),
        *(("attempt", attempt, _capture_attempt) for attempt in store.uncaptured_attempts(SWEEP)),
    ]
    sources = sorted(sources, key=lambda source: source[1]["finished"])[:SWEEP]
    for kind, row, read in sources:
        try:
            records = read(controller, row)
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                store.add_failure_records(db, records)
                store.mark_failure_captured(db, kind, row["id"], now)
        except Exception as exc:
            note = type(exc).__name__
            log.warning(
                "No failure record for %s %s (%s)",
                kind,
                row["id"],
                note,
                extra=log_context("failure-memory", repo=row["repo"]),
            )
            with store.connect() as db:
                store.mark_failure_captured(db, kind, row["id"], now, note)
    return len(sources)


def _capture_run(controller, run: dict) -> list[dict]:
    if run["state"] not in ("failure", "error"):
        return []
    return run_records(run, controller.reports(run), controller.redaction(run["repo"]))


def _capture_attempt(controller, attempt: dict) -> list[dict]:
    return [attempt_record(attempt, controller.redaction(attempt["repo"]), attempt["finished"])]
