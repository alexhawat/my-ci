"""Aggregate per-check timings for dashboard analytics."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from typing import Any

from localci import ci_report

_ACT_DURATION = re.compile(r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)(ms|[uµμn]s|h|m|s)")
_UNIT_SECONDS = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ns": 1e-9}
REGRESSION_MIN_SECONDS = 5.0
REGRESSION_RATIO = 1.2


def parse_act_duration(text: str) -> float | None:
    value = (text or "").strip()
    total = 0.0
    offset = 0
    while offset < len(value):
        match = _ACT_DURATION.match(value, offset)
        if not match:
            return None
        total += float(match[1]) * _UNIT_SECONDS[match[2]]
        offset = match.end()
    return total if total > 0 and math.isfinite(total) else None


def percentile(samples: list[float], p: float) -> float | None:
    if not samples:
        return None
    if len(samples) == 1:
        return samples[0]
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * (p / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    weight = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * weight


def step_duration(step: dict[str, Any]) -> float | None:
    """Time spent executing a step, excluding queue and policy skips."""
    if step.get("never_started") or step.get("skipped_by_policy"):
        return None
    if step.get("state") in ("queued", "skipped", "blocked", "not run", "skipped_by_policy"):
        return None
    start = step.get("started")
    finish = step.get("finished")
    if not isinstance(start, (int, float)) or not isinstance(finish, (int, float)) or finish < start:
        return None
    return float(finish - start)


def _gating_workflow(step: dict[str, Any]) -> bool:
    if step.get("skipped_by_policy"):
        return False
    return step.get("state") not in {"skipped", "not run"}


def collect_run_timings(run: dict[str, Any], db: sqlite3.Connection) -> list[dict[str, Any]]:
    """Structured durations for one run: queue, workflow checks, jobs, and act steps."""
    rows: list[dict[str, Any]] = []
    base = {
        "run_id": run["id"],
        "repo": run["repo"],
        "created": float(run["created"]),
    }
    started = run.get("started")
    if isinstance(started, (int, float)) and started >= run["created"]:
        rows.append(
            {
                **base,
                "level": "queue",
                "workflow": "",
                "job": "",
                "step": "",
                "duration_seconds": started - run["created"],
                "gating": 0,
            }
        )

    steps = json.loads(run["steps"]) if isinstance(run["steps"], str) else run["steps"]
    for step in steps:
        duration = step_duration(step)
        if duration is None:
            continue
        rows.append(
            {
                **base,
                "level": "workflow",
                "workflow": step["name"],
                "job": "",
                "step": "",
                "duration_seconds": duration,
                "gating": int(_gating_workflow(step)),
            }
        )

    if not db.execute("SELECT 1 FROM run_events WHERE run_id=? LIMIT 1", (run["id"],)).fetchone():
        return _merge_repeated(rows)

    store_rows = db.execute(
        "SELECT timestamp,phase,job,message FROM run_events WHERE run_id=? AND phase!='mergeCraft' ORDER BY id LIMIT 50000",
        (run["id"],),
    ).fetchall()

    class _Store:
        @staticmethod
        def rows(query: str, args: tuple):
            if "run_events" in query:
                return store_rows
            raise AssertionError(query)

    jobs = ci_report.evidence({"id": run["id"]}, _Store(), lambda value: value)
    for job in jobs:
        if isinstance(job.get("started"), (int, float)) and isinstance(job.get("finished"), (int, float)):
            duration = job["finished"] - job["started"]
            if duration >= 0:
                rows.append(
                    {
                        **base,
                        "level": "job",
                        "workflow": job["workflow"],
                        "job": job["name"],
                        "step": "",
                        "duration_seconds": float(duration),
                        "gating": int(job.get("state") != "skipped"),
                    }
                )
        for check in job.get("checks", []):
            duration = parse_act_duration(str(check.get("duration") or ""))
            if duration is None:
                continue
            rows.append(
                {
                    **base,
                    "level": "step",
                    "workflow": job["workflow"],
                    "job": job["name"],
                    "step": check["name"],
                    "duration_seconds": duration,
                    "gating": int(check.get("state") not in {"skipped"}),
                }
            )
    return _merge_repeated(rows)


def _merge_repeated(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per run and entity: step names repeat within a job, so add their times up."""
    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        key = _entity_key(row["level"], row["workflow"], row["job"], row["step"])
        if key in merged:
            merged[key]["duration_seconds"] += row["duration_seconds"]
            merged[key]["gating"] = max(merged[key]["gating"], row["gating"])
        else:
            merged[key] = dict(row)
    return list(merged.values())


def persist_run_timings(db: sqlite3.Connection, run_id: str) -> None:
    row = db.execute("SELECT id,repo,created,started,steps FROM runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        return
    timings = collect_run_timings(dict(row), db)
    db.execute("DELETE FROM run_timings WHERE run_id=?", (run_id,))
    db.executemany(
        """INSERT INTO run_timings(
            run_id,repo,created,level,workflow,job,step,duration_seconds,gating
        ) VALUES(?,?,?,?,?,?,?,?,?)""",
        [
            (
                item["run_id"],
                item["repo"],
                item["created"],
                item["level"],
                item["workflow"],
                item["job"],
                item["step"],
                item["duration_seconds"],
                item["gating"],
            )
            for item in timings
        ],
    )


def backfill_run_timings(db: sqlite3.Connection) -> None:
    for row in db.execute("SELECT id,repo,created,started,steps FROM runs WHERE finished IS NOT NULL"):
        persist_run_timings(db, row["id"])


def _timing_rows(db: sqlite3.Connection, start: float, end: float, repo: str | None) -> list[sqlite3.Row]:
    query = "SELECT level,workflow,job,step,duration_seconds,gating FROM run_timings WHERE created>=? AND created<?"
    args: list[Any] = [start, end]
    if repo:
        query += " AND repo=?"
        args.append(repo)
    return db.execute(query, tuple(args)).fetchall()


def _entity_key(level: str, workflow: str, job: str, step: str) -> tuple[str, str, str, str]:
    return (level, workflow, job, step)


def _summarize(samples: list[float]) -> dict[str, float | int | None]:
    return {
        "samples": len(samples),
        "p50_seconds": percentile(samples, 50),
        "p95_seconds": percentile(samples, 95),
        "total_seconds": round(sum(samples), 3),
    }


def _slowest(gating: dict[tuple[str, str, str, str], list[float]], limit: int = 15) -> list[dict[str, Any]]:
    ranked = []
    for (level, workflow, job, step), values in gating.items():
        summary = _summarize(values)
        if not summary["samples"]:
            continue
        ranked.append(
            {
                "level": level,
                "workflow": workflow,
                "job": job,
                "step": step,
                "label": _label(level, workflow, job, step),
                **summary,
            }
        )
    ranked.sort(key=lambda item: (-(item["p95_seconds"] or 0), -item["total_seconds"]))
    return ranked[:limit]


def _label(level: str, workflow: str, job: str, step: str) -> str:
    if level == "queue":
        return "Queue wait"
    if level == "workflow":
        return workflow
    if level == "job":
        return f"{workflow} → {job}" if workflow else job
    return f"{job} → {step}" if job else step


def regression_flags(
    current: dict[tuple[str, str, str, str], list[float]],
    previous: dict[tuple[str, str, str, str], list[float]],
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    for key, cur_values in current.items():
        prev_values = previous.get(key)
        if not prev_values:
            continue
        cur_p95 = percentile(cur_values, 95)
        prev_p95 = percentile(prev_values, 95)
        if cur_p95 is None or prev_p95 is None or prev_p95 <= 0:
            continue
        delta = cur_p95 - prev_p95
        if delta <= 0:
            continue
        # Both: seconds on an hour-long job and a doubled 0.1 s step are noise.
        if delta < REGRESSION_MIN_SECONDS or cur_p95 < prev_p95 * REGRESSION_RATIO:
            continue
        level, workflow, job, step = key
        flags.append(
            {
                "level": level,
                "workflow": workflow,
                "job": job,
                "step": step,
                "label": _label(level, workflow, job, step),
                "previous_p95_seconds": round(prev_p95, 3),
                "current_p95_seconds": round(cur_p95, 3),
                "delta_seconds": round(delta, 3),
            }
        )
    flags.sort(key=lambda item: item["delta_seconds"], reverse=True)
    return flags


def build_timing_payload(
    db: sqlite3.Connection, *, days: int, now: float, repo: str | None
) -> dict[str, Any]:
    current_start = now - days * 86400
    previous_start = now - 2 * days * 86400
    current_rows = _timing_rows(db, current_start, now, repo)
    previous_rows = _timing_rows(db, previous_start, current_start, repo)

    by_entity: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)
    gating: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)

    for row in current_rows:
        key = _entity_key(row["level"], row["workflow"], row["job"], row["step"])
        value = float(row["duration_seconds"])
        by_entity[key].append(value)
        if row["gating"]:
            gating[key].append(value)

    prev_by_entity: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)
    for row in previous_rows:
        key = _entity_key(row["level"], row["workflow"], row["job"], row["step"])
        prev_by_entity[key].append(float(row["duration_seconds"]))

    workflows = []
    jobs = []
    steps = []
    for (level, workflow, job, step), values in sorted(by_entity.items()):
        target = {
            "level": level,
            "workflow": workflow,
            "job": job,
            "step": step,
            "label": _label(level, workflow, job, step),
            **_summarize(values),
        }
        if level == "workflow":
            workflows.append(target)
        elif level == "job":
            jobs.append(target)
        elif level == "step":
            steps.append(target)

    regressions = regression_flags(by_entity, prev_by_entity)
    queue = by_entity.get(("queue", "", "", ""), [])

    return {
        "window_days": days,
        "repo": repo,
        "queue": _summarize(queue),
        "workflows": workflows,
        "jobs": jobs,
        "steps": steps,
        "slowest_gating": _slowest(gating),
        "regressions": regressions[:20],
        "note": "Workflow timings come from recorded check steps. Job and step timings are parsed from retained act output when run events are still available.",
    }
