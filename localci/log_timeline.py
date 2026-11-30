"""Search retained workflow events and bounded service output in one timeline."""

import errno
import hashlib
import heapq
import json
import math
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from localci import updater
from localci.service_logs import SERVICES, clean_output, open_log, retained_logs

SCAN_SIZE = 2_000
PAGE_SIZE = 100
SQLITE_MAX = (1 << 63) - 1
SOURCES = ("run", "legacy-run", "dashboard", "worker", "update")
LEVELS = ("debug", "info", "success", "warning", "error")
HEADER = re.compile(r"^(\S+Z) \[(\w+)](?: |\t)(.*)")
OLD_START = re.compile(r"^Starting run ([0-9a-f]{32}) for ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+) #([1-9][0-9]*)$")
OLD_RUN_MESSAGE = re.compile(
    r"^(?:Setup failed for run |GitHub publication failed for run |Run )([0-9a-f]{32})(?: could not be finalized)?$"
)
Cursor = tuple[float, int, int]


@dataclass(slots=True)
class Entry:
    timestamp: float | None
    source: str
    sequence: int
    level: str
    tag: str
    message: str
    repo: str = ""
    pr: int | None = None
    run: str = ""
    attempt: int | None = None
    merge: str = ""
    phase: str = ""
    job: str = ""
    legacy: bool = False

    @property
    def key(self) -> Cursor:
        return self.timestamp or 0, SOURCES.index("legacy-run" if self.legacy else self.source), self.sequence


def parse_cursor(value: str) -> Cursor:
    if not value:
        return float(SQLITE_MAX), len(SOURCES), SQLITE_MAX
    try:
        seconds, rank, sequence = value.split(",")
        cursor = (float(seconds), int(rank), int(sequence))
        if (
            math.isfinite(cursor[0])
            and 0 <= cursor[0] <= SQLITE_MAX
            and 0 <= cursor[1] < len(SOURCES)
            and 0 < cursor[2] <= SQLITE_MAX
        ):
            return cursor
    except ValueError:
        pass
    raise ValueError("Invalid log cursor")


def level(raw: str) -> str:
    normalized = {"critical": "error", "warn": "warning"}.get(raw.lower(), raw.lower())
    return normalized if normalized in LEVELS else "info"


def message_level(message: str) -> str:
    if re.search(
        r"^\s*(?:errors?|fatal|failed|failure)\b|❌|\b(?:command not found|permission denied)\b",
        message,
        re.I,
    ):
        return "error"
    if re.search(r"^\s*warn(?:ing)?\b|⚠", message, re.I):
        return "warning"
    return "info"


def service_entries(text: str, source: str):
    repeated = Counter()
    entry = None
    for line in text.splitlines():
        match = HEADER.match(line)
        try:
            timestamp = datetime.fromisoformat(match[1]).timestamp() if match else None
        except ValueError:
            timestamp = None
        if timestamp is None and entry is not None:
            entry.message += "\n" + line
            continue
        if entry is not None:
            yield entry
        digest = hashlib.blake2b(line.encode(), digest_size=8).digest()
        # Hash is stable when rotation moves a line to another file. Keep repeated
        # legacy lines with identical text and timestamps independently pageable.
        sequence = (int.from_bytes(digest) & ((1 << 44) - 1)) << 18
        repeated[digest] += 1
        sequence += repeated[digest]
        severity, message = (level(match[2]), match[3]) if match and timestamp is not None else ("info", line)
        metadata = {}
        if message.startswith("{"):
            context, separator, body = message.partition("\t")
            if separator:
                try:
                    parsed = json.loads(context)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    metadata, message = parsed, body
        if source == "worker" and not metadata:
            if started := OLD_START.fullmatch(message):
                rid, repo, number = started.groups()
                metadata = {"run": rid, "repo": repo, "pr": int(number), "tag": "run-start"}
            elif related := OLD_RUN_MESSAGE.fullmatch(message):
                metadata = {"run": related[1], "tag": "legacy-worker"}
        number = metadata.get("pr")
        if isinstance(number, str) and re.fullmatch(r"[1-9][0-9]{0,18}", number):
            number = int(number)
        entry = Entry(
            timestamp,
            source,
            sequence,
            severity,
            str(metadata.get("tag", source)),
            message,
            repo=str(metadata.get("repo", "")),
            pr=number if type(number) is int else None,
            run=str(metadata.get("run", "")),
            attempt=metadata.get("attempt") if type(metadata.get("attempt")) is int else None,
            merge=str(metadata.get("merge", "")),
        )
    if entry is not None:
        yield entry


def update_entries(stored: dict, redactions: list[str]):
    if not stored.get("state") and not stored.get("log") and not stored.get("error"):
        return
    timestamp = stored.get("finished") or stored.get("started") or stored.get("requested")
    state = stored.get("state")
    if state:
        severity = {"failed": "error", "succeeded": "success", "cancelled": "warning"}.get(state, "info")
        yield Entry(timestamp, "update", 1, severity, "update", f"Update {state}")
    errors = [("error", clean_output(stored["error"], redactions))] if stored.get("error") else []
    lines = [
        (message_level(line), line) for line in clean_output(stored.get("log", ""), redactions).splitlines()
    ]
    for number, (severity, line) in enumerate(lines + errors, 2):
        yield Entry(timestamp, "update", number, severity, "update", line)


def workflow_batch(store, cursor: Cursor, run_id: str, *, legacy: bool):
    seconds, cursor_rank, sequence = cursor
    rank = SOURCES.index("legacy-run" if legacy else "run")
    boundary = SQLITE_MAX if cursor_rank > rank else sequence if cursor_rank == rank else 0
    order = (seconds, boundary)
    table = "legacy_log_events" if legacy else "run_events"
    details = "'' AS phase,'' AS job" if legacy else "e.phase,e.job"
    if run_id:
        restriction = "e.run_id=? AND "
        parameters = (run_id, *order, SCAN_SIZE + 1)
    else:
        restriction = ""
        parameters = (*order, SCAN_SIZE + 1)
    rows = store.rows(
        f"""SELECT e.id,e.timestamp,{details},e.level,e.message,r.id AS run,r.repo,r.pr,r.attempt
        FROM {table} e JOIN runs r ON e.run_id=r.id
        WHERE {restriction}(e.timestamp,e.id)<(?,?)
        ORDER BY e.timestamp DESC,e.id DESC LIMIT ?""",
        parameters,
    )
    entries = [
        Entry(
            row["timestamp"],
            "run",
            row["id"],
            level(row["level"]),
            "legacy-output" if legacy else "workflow",
            row["message"],
            row["repo"],
            row["pr"],
            row["run"],
            row["attempt"],
            phase=row["phase"],
            job=row["job"],
            legacy=legacy,
        )
        for row in rows[:SCAN_SIZE]
    ]
    return entries, entries[-1].key if len(rows) > SCAN_SIZE else None


def searchable(entry: Entry) -> str:
    pr = f"{entry.repo} #{entry.pr}" if entry.pr else entry.repo
    attempt = f"Attempt {entry.attempt} {entry.run}" if entry.attempt else entry.run
    merge = f"Merge #{entry.pr} {entry.merge}" if entry.tag == "merge" else ""
    return " ".join(
        [entry.message, entry.source, entry.level, entry.tag, entry.phase, entry.job, pr, attempt, merge]
    ).casefold()


def index_legacy_run(root: Path, store) -> bool:
    """Import one completed, raw-only workflow without changing its report evidence."""
    rows = store.rows(
        """SELECT r.id,r.started FROM runs r WHERE r.finished IS NOT NULL AND r.started IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM legacy_log_imports i WHERE i.run_id=r.id)
        AND NOT EXISTS (SELECT 1 FROM run_events e WHERE e.run_id=r.id)
        ORDER BY r.created DESC LIMIT 1"""
    )
    if not rows:
        return False
    run = rows[0]
    rid = run["id"]
    events = []
    if re.fullmatch("[0-9a-f]{32}", rid):
        try:
            with open_log(root / "logs" / f"{rid}.log") as (stream, _):
                output = clean_output(stream.read(9_000_000).decode(errors="replace"))
                for decoded in output.splitlines()[:50_000]:
                    stamp, _, message = decoded.partition(" ")
                    try:
                        parsed = datetime.fromisoformat(stamp)
                        if parsed.tzinfo is None:
                            raise ValueError
                        timestamp = parsed.timestamp()
                    except ValueError:
                        timestamp, message = run["started"], decoded
                    if message:
                        events.append((rid, timestamp, message_level(message), message))
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ELOOP, errno.EINVAL, errno.ENOTDIR):
                raise
    with store.connect() as db:
        if db.execute("SELECT 1 FROM runs WHERE id=?", (rid,)).fetchone():
            db.execute("INSERT INTO legacy_log_imports(run_id) VALUES(?)", (rid,))
            db.executemany(
                "INSERT INTO legacy_log_events(run_id,timestamp,level,message) VALUES(?,?,?,?)", events
            )
    return True


def timeline(
    root: Path,
    store,
    *,
    source: str,
    cursor: Cursor,
    run_id: str,
    query: str,
    levels: frozenset[str],
    excluded_levels: frozenset[str],
    tag: str,
    repo: str,
    pr: int | None,
    attempt: int | None,
    merge: str,
    redactions: list[str],
):
    entries = []
    frontiers = []
    if source in ("all", "run") and not merge:
        for legacy in (False, True):
            batch, boundary = workflow_batch(store, cursor, run_id, legacy=legacy)
            entries.extend(batch)
            if boundary is not None:
                frontiers.append(boundary)
    frontier = max(frontiers, default=None)
    query, tag, repo, merge = (value.casefold() for value in (query, tag, repo, merge))

    def retained_entries():
        yield from entries
        for service in SERVICES:
            if source in ("all", "service", service):
                try:
                    output, _ = retained_logs(root, service, full=True)
                except OSError:
                    continue
                yield from service_entries(output, service)
        if source in ("all", "service", "update"):
            yield from update_entries(updater.load(store), redactions)

    def matches(entry: Entry):
        return (
            entry.key < cursor
            and (frontier is None or entry.key >= frontier)
            and (not run_id or entry.run == run_id)
            and (not levels or entry.level in levels)
            and entry.level not in excluded_levels
            and (not tag or tag in " ".join([entry.tag, entry.phase, entry.job]).casefold())
            and (not repo or entry.repo.casefold() == repo)
            and (pr is None or entry.pr == pr)
            and (attempt is None or entry.attempt == attempt)
            and (not merge or entry.merge.startswith(merge))
            and (not query or query in searchable(entry))
        )

    matches_page = heapq.nlargest(PAGE_SIZE + 1, filter(matches, retained_entries()), key=lambda row: row.key)
    page = matches_page[:PAGE_SIZE]
    next_key = page[-1].key if len(matches_page) > PAGE_SIZE else frontier
    return {
        "events": [asdict(row) for row in page],
        "next": ",".join(map(str, next_key)) if next_key else None,
    }
