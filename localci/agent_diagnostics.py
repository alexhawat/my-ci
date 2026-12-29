"""Bounded, redacted run logs and CI timing summaries for the agent API and MCP."""

from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Literal, get_args

from fastapi import HTTPException

from localci.runner import redact, redaction_values
from localci.service_logs import open_log
from localci.timing_analytics import step_duration

RUN_ID = re.compile(r"^[0-9a-f]{32}$")

DEFAULT_LOG_BYTES = 65_536
MAX_LOG_BYTES = 131_072
STEP_SCAN_BYTES = 32 * 1024 * 1024
OMITTED = b"[part of a line longer than the limit omitted]\n"

AnalyticsDays = Literal[1, 7, 14, 30, 90]


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (len(ordered) - 1) * p / 100.0
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(ordered[int(rank)], 3)
    weight = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * weight, 3)


def _summary_block(values: list[float]) -> dict:
    return {
        "count": len(values),
        "p50_seconds": _percentile(values, 50),
        "p95_seconds": _percentile(values, 95),
    }


def _run_secrets(controller, repo: str) -> list[str]:
    values = redaction_values(controller.secrets(repo, "ci"), controller.secrets(repo, "review"))
    if controller.github.token_path.is_file():
        try:
            values.append(controller.github.token())
        except (OSError, RuntimeError):
            pass
    return values


def _clip_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LOG_BYTES
    return max(1, min(int(limit), MAX_LOG_BYTES))


def _window(
    data: Callable[[int, int], bytes], total: int, offset: int, limit: int, tail: int | None
) -> tuple[int, int, bytes]:
    """The bytes to return as (start, end, content), cut at line breaks.

    Whole lines keep a secret from being split across two answers, where redaction would
    see neither half, and let ``end`` be the next offset without losing text. A single line
    longer than ``limit`` cannot be returned whole; it is skipped with a note instead.
    """
    if tail is not None:
        start = max(0, total - min(tail, limit))
    else:
        start = min(offset, total)
    end = min(start + limit, total)
    # One byte more on the left tells whether ``start`` already begins a line.
    lead = min(start, 1)
    raw = data(start - lead, end - start + lead)
    if lead and not raw.startswith(b"\n"):
        cut = raw.find(b"\n", 1)
        if cut < 0:
            return start, end, OMITTED if end > start else b""
        start += cut
        raw = raw[cut:]
        lead = 1
    raw = raw[lead:]
    if end < total and not raw.endswith(b"\n"):
        cut = raw.rfind(b"\n") + 1
        if not cut:
            # After skipping a partial line, the next line only had the remainder
            # of the window. Retry it with a full page before deciding it is too long.
            if start > offset:
                return offset, start, OMITTED
            return start, end, OMITTED
        raw, end = raw[:cut], start + cut
    return start, end, raw


def _extract_step_section(raw: bytes, step: str) -> tuple[bytes, bool]:
    """Return bytes for one workflow section and whether the marker was found."""
    if not step:
        return raw, True
    # The runner writes each marker as a line of its own; job output is prefixed "[job]".
    # Runner._log prepends a UTC timestamp. Also support unstamped logs.
    prefix = rb"^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}\+00:00 )?--- "
    marker = re.search(prefix + re.escape(step.encode()) + rb" ---\n", raw, re.M)
    if not marker:
        return b"", False
    following = re.compile(prefix + rb".+ ---$", re.M).search(raw, marker.end())
    return raw[marker.end() : following.start() if following else len(raw)], True


def read_run_log(
    controller,
    run_id: str,
    *,
    offset: int = 0,
    limit: int | None = None,
    tail: int | None = None,
    step: str | None = None,
) -> dict:
    if not RUN_ID.fullmatch(run_id):
        raise HTTPException(404, "Unknown run")
    rows = controller.store.rows("SELECT repo FROM runs WHERE id=?", (run_id,))
    if not rows:
        raise HTTPException(404, "Unknown run")
    repo = rows[0]["repo"]
    path = controller.root / "logs" / f"{run_id}.log"
    limit = _clip_limit(limit)
    if offset < 0:
        raise HTTPException(400, "offset must be non-negative")
    if tail is not None and tail < 0:
        raise HTTPException(400, "tail must be non-negative")
    if step is not None and not step.strip():
        raise HTTPException(400, "step must be non-empty when set")
    secrets = _run_secrets(controller, repo)

    answer = {
        "run_id": run_id,
        "total_bytes": 0,
        "offset": 0,
        "limit": limit,
        "returned_bytes": 0,
        "truncated_at_start": False,
        "truncated_at_end": False,
        "next_offset": None,
        "step": step.strip() if step else None,
        "step_found": None,
        "content": "",
    }
    try:
        with open_log(path) as (stream, metadata):
            total = answer["total_bytes"] = metadata.st_size
            if step:
                section, found = _extract_step_section(stream.read(min(total, STEP_SCAN_BYTES)), step.strip())
                answer["step_found"] = found
                if not found:
                    return answer
                total = len(section)

                def data(start: int, length: int) -> bytes:
                    return section[start : start + length]
            else:

                def data(start: int, length: int) -> bytes:
                    stream.seek(start)
                    return stream.read(length)

            start, end, raw = _window(data, total, offset, limit, tail)
    except FileNotFoundError:
        return {**answer, "content": "Waiting for worker…"}
    except OSError:
        raise HTTPException(404, "Retained run log is unavailable") from None

    content = redact(raw.decode(errors="replace"), secrets)
    return {
        **answer,
        "offset": start,
        "returned_bytes": len(content.encode()),
        "truncated_at_start": start > 0,
        "truncated_at_end": end < total,
        # Offsets count raw bytes of the log (or of the step), so page with this value.
        "next_offset": end if end < total else None,
        "content": content,
    }


def _cutoff(days: int, now: float) -> float:
    if days not in get_args(AnalyticsDays):
        raise HTTPException(400, "Choose 1, 7, 14, 30, or 90 days")
    return now - days * 86400


def _timing_runs(store, *, repo: str | None, days: int):
    # Raw runs expire after 14 days. Usage starts when a worker claims a run
    # and survives for 90 days, as do the optional queue and workflow samples.
    # Read both sources in one snapshot so pruning cannot cause a gap or duplicate.
    now = time.time()
    return store.rows(
        """SELECT r.repo, r.state, r.started IS NOT NULL AS ran,
                  MAX(0, r.started - r.created) AS queue_seconds,
                  CASE WHEN r.started IS NULL THEN NULL
                       WHEN r.finished IS NOT NULL THEN MAX(0, r.finished - r.started)
                       WHEN r.state = 'running' THEN MAX(0, ?3 - r.started)
                       ELSE NULLIF(u.duration_seconds, 0) END AS duration_seconds
           FROM runs r LEFT JOIN run_usage u ON u.run_id = r.id
           WHERE r.created >= ?1 AND (?2 IS NULL OR r.repo = ?2)
           UNION ALL
           SELECT u.repo, u.state, 1, q.duration_seconds, u.duration_seconds
           FROM run_usage u
           LEFT JOIN run_timings q ON q.run_id = u.run_id AND q.level = 'queue'
           WHERE u.created >= ?1 AND (?2 IS NULL OR u.repo = ?2)
             AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id = u.run_id)""",
        (_cutoff(days, now), repo or None, now),
    )


def _rates(rows: list[dict]) -> dict:
    terminal = [r for r in rows if r["state"] not in ("queued", "running") and r["ran"]]
    passed = sum(1 for r in terminal if r["state"] == "success")
    failed = sum(1 for r in terminal if r["state"] in {"failure", "error", "blocked"})
    denom = len(terminal)
    return {
        "finished_runs": denom,
        "passed": passed,
        "failed": failed,
        "pass_rate": round(passed / denom, 4) if denom else None,
        "fail_rate": round(failed / denom, 4) if denom else None,
    }


def timing_stats(store, *, repo: str | None = None, days: int = 30) -> dict:
    rows = _timing_runs(store, repo=repo, days=days)
    durations: list[float] = []
    queues: list[float] = []
    by_repo: dict[str, dict] = {}
    for row in rows:
        duration = row["duration_seconds"]
        if duration is not None:
            durations.append(duration)
        queue = row["queue_seconds"]
        if queue is not None:
            queues.append(queue)
        bucket = by_repo.setdefault(
            row["repo"],
            {"durations": [], "queues": [], "rows": []},
        )
        bucket["rows"].append(row)
        if duration is not None:
            bucket["durations"].append(duration)
        if queue is not None:
            bucket["queues"].append(queue)
    rates = _rates(rows)
    repos_out = []
    for name in sorted(by_repo):
        entry = by_repo[name]
        repos_out.append(
            {
                "repo": name,
                "runs": len(entry["rows"]),
                "duration": _summary_block(entry["durations"]),
                "queue": _summary_block(entry["queues"]),
                "rates": _rates(entry["rows"]),
            }
        )
    return {
        "days": days,
        "repo": repo,
        "runs": len(rows),
        "duration": _summary_block(durations),
        "queue": _summary_block(queues),
        "rates": rates,
        "repositories": repos_out,
    }


def slowest_steps(store, *, repo: str | None = None, days: int = 30, limit: int = 10) -> dict:
    limit = max(1, min(int(limit), 50))
    # A run's top-level steps are persisted at workflow level. Job and act
    # step rows measure nested work and must not enter this ranking.
    rows = store.rows(
        """SELECT r.created, r.steps, NULL AS workflow, NULL AS duration_seconds
           FROM runs r WHERE r.created >= ?1 AND (?2 IS NULL OR r.repo = ?2)
           UNION ALL
           SELECT t.created, NULL, t.workflow, t.duration_seconds
           FROM run_timings t
           WHERE t.created >= ?1 AND (?2 IS NULL OR t.repo = ?2)
             AND t.level = 'workflow' AND t.gating = 1
             AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.id = t.run_id)
           ORDER BY created""",
        (_cutoff(days, time.time()), repo or None),
    )
    per_step: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if row["workflow"]:
            per_step[row["workflow"]].append(row["duration_seconds"])
            continue
        try:
            steps = json.loads(row["steps"]) if isinstance(row["steps"], str) else row["steps"]
        except (TypeError, ValueError):
            continue
        if not isinstance(steps, list):
            continue
        for step in steps:
            if not isinstance(step, dict):
                continue
            duration = step_duration(step)
            name = step.get("name")
            if not name or duration is None:
                continue
            per_step[str(name)].append(duration)
    ranked = []
    for name, values in per_step.items():
        ranked.append(
            {
                "step": name,
                "samples": len(values),
                "total_seconds": round(sum(values), 3),
                "p95_seconds": _percentile(values, 95),
            }
        )
    ranked.sort(key=lambda item: (item["p95_seconds"] or 0.0, item["total_seconds"]), reverse=True)
    return {
        "days": days,
        "repo": repo,
        "limit": limit,
        "steps": ranked[:limit],
    }
