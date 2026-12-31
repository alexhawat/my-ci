"""What the dashboard and the agent API may do to a lane: read the lanes and one attempt,
pause or resume a lane, and record an operator request (retry, release, promote now).

None of these calls GitHub. A request is stored and the execution worker applies it at
the lane's next pass (``LaneEngine.requests``). Pausing and resuming change the lane's
``paused`` flag in the stored repository config through ``Store.pause_lane`` and
``Store.resume_lane``, its only writers: a whole-config save keeps the stored value.
"""

from __future__ import annotations

import json
import re

from fastapi import HTTPException

from localci.lane_engine import utc_midnight
from localci.lanes import repo_lanes
from localci.runner import redact, redaction_values

# The end of an attempt's agent log the dashboard shows; the rest stays on disk.
ATTEMPT_LOG_BYTES = 65_536
ATTEMPT_LOG_CUT = "[… earlier output omitted; the start of this log is on the worker host]\n"
# An attempt id names a folder under $LOCALCI_DATA/lanes/: a plain name, never a path.
ATTEMPT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# States a routed pull request never leaves (``lane_engine.FINISHED``).
LEFT_THE_LANE = ("merged", "released")
STILL_IN_THE_LANE = ("waiting", "red", "fixing", "green", "parked")


def lanes_payload(store) -> dict:
    """``GET /api/lanes``, for the dashboard and the agent API alike: per repository with
    lanes, its lanes, the last pass result, the routed pull requests (and promotion pull
    requests, and my-ci's fixes of the staging branch) each with its attempts, the attempts
    tied to no pull request, the promotions, why each paused lane was paused, the sync branches
    my-ci left alone per lane, which lanes have
    a promote-now request waiting and what each lane's attempts were charged today (UTC)."""
    results = store.lane_results()
    midnight = utc_midnight()
    repos = []
    for repo in store.rows("SELECT name,config FROM repos ORDER BY name"):
        rules = repo_lanes(json.loads(repo["config"]))
        if not rules:
            continue
        name = repo["name"]
        attempts: dict[int, list[dict]] = {}
        for row in store.lane_attempts(name):
            attempts.setdefault(row["number"], []).append(
                {**{k: v for k, v in row.items() if k != "repo"}, "checks": json_list(row["checks"])}
            )
        rows = store.lane_prs(name)
        prs = [
            {**{k: v for k, v in row.items() if k != "repo"}, "attempts": attempts.get(row["number"], [])}
            for row in rows
        ]
        numbers = {row["number"] for row in rows}
        promotions = [
            {**{k: v for k, v in row.items() if k != "repo"}, "included": json_list(row["included"])}
            for row in store.lane_promotions(name)
        ]
        paused = {lane["id"] for lane in rules if lane["paused"]}
        requested = store.lane_promotion_requests(name)
        # Sync branches my-ci left alone (it cannot prove it made their last commit), by
        # lane, oldest first, until they are gone from GitHub; my-ci never deletes them.
        left_branches: dict[str, list[dict]] = {}
        for branch, entry in sorted(
            store.lane_promotion_work(name)["left"].items(), key=lambda item: float(item[1].get("at") or 0)
        ):
            left_branches.setdefault(str(entry.get("lane") or ""), []).append(
                {"branch": branch, "at": entry.get("at"), "why": str(entry.get("why") or "")}
            )
        repos.append(
            {
                "name": name,
                "lanes": rules,
                "result": results.get(name),
                "prs": prs,
                "promotions": promotions,
                # Why and when each paused lane was paused, by lane id.
                "paused_reasons": {
                    lane: entry for lane, entry in store.lane_pause_reasons(name).items() if lane in paused
                },
                "left_branches": left_branches,
                # Per lane: a promote-now request waits for the worker's promote step.
                "promote_requested": {lane["id"]: lane["id"] in requested for lane in rules},
                # Attempts tied to no tracked pull request: a fix of the staging branch
                # (number 0) that pushed nothing, or is still running.
                "staging_attempts": [
                    attempt
                    for number, items in attempts.items()
                    if number not in numbers
                    for attempt in items
                ],
                # Per lane: what its attempts were charged since midnight UTC, against
                # ``fix.daily_usd``.
                "fix_spent_today": {
                    lane["id"]: store.lane_spent_since(name, lane["id"], midnight) for lane in rules
                },
            }
        )
    return {"settings": store.lane_settings(), "repos": repos}


def json_list(value: str) -> list:
    """A stored JSON list column; anything else reads as empty."""
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def lane_config(store, name: str, lane_id: str) -> tuple[dict, dict]:
    """The repository's saved config and its lane ``lane_id``; 404 for either unknown."""
    try:
        config = json.loads(store.repo(name)["config"])
    except KeyError:
        raise HTTPException(404, "Unknown repository") from None
    for lane in repo_lanes(config):
        if lane["id"] == lane_id:
            return config, lane
    raise HTTPException(404, "Unknown lane")


def pause_lane(store, name: str, lane_id: str) -> dict:
    """Pause the lane; nothing else in the config changes. Idempotent."""
    lane_config(store, name, lane_id)
    if not store.pause_lane(name, lane_id, reason="paused by the operator"):
        raise HTTPException(404, "Unknown lane")
    return {"lane": lane_id, "paused": True}


def resume_lane(store, name: str, lane_id: str) -> dict:
    """Lift the lane's pause; nothing else in the config changes. Idempotent."""
    lane_config(store, name, lane_id)
    if not store.resume_lane(name, lane_id):
        raise HTTPException(404, "Unknown lane")
    return {"lane": lane_id, "paused": False}


def request_promotion(store, name: str, lane_id: str) -> dict:
    """Store a promote-now request for the lane; the worker's promote step consumes it and
    opens a promotion when the staging branch is ahead of the target. A lane that is off,
    does not promote or is paused refuses it, in that order, and stores nothing: a request nobody acts on would
    say something is queued when it is not, and fire later when nobody expects it."""
    _, lane = lane_config(store, name, lane_id)
    if not lane["enabled"]:
        raise HTTPException(409, f"Lane {lane_id} is off")
    if not lane["promote"]["enabled"]:
        raise HTTPException(409, f"Promotion is off for lane {lane_id}")
    if lane["paused"]:
        raise HTTPException(409, f"Lane {lane_id} is paused")
    store.request_lane_promotion(name, lane_id)
    follows = f"the next lane pass opens a promotion if {lane['staging_branch']} is ahead of its target"
    return {"lane": lane_id, "requested": True, "next": follows}


def request_lane_pr(store, name: str, lane_id: str, number: int, request: str) -> dict:
    """Store ``retry`` (a parked pull request) or ``release`` (one still in the lane)."""
    lane_config(store, name, lane_id)
    row = next(
        (
            row
            for row in store.lane_prs(name)
            if row["number"] == number and row["lane"] == lane_id and row["kind"] == "routed"
        ),
        None,
    )
    if row is None:
        raise HTTPException(404, "Unknown pull request")
    if request == "retry":
        states, refusal = ("parked",), "Only a parked pull request can be retried"
    else:
        states, refusal = STILL_IN_THE_LANE, "This pull request has already left the lane"
    if row["state"] not in states or not store.set_lane_pr_request(name, number, lane_id, request, states):
        raise HTTPException(409, refusal)
    return {"lane": lane_id, "number": number, "request": request}


def lane_attempt(controller, attempt_id: str, *, with_log: bool = True) -> dict:
    """One attempt with its summary and the end of its agent log, redacted with the
    repository's CI and review credentials. An unknown id, or one that is not a plain
    name, is 404 and reads no file. Without ``with_log`` (the agent API) the log is left
    out and only its size is given as ``log_bytes``: the redaction covers the configured
    credentials only, not whatever else the fix agent printed."""
    if not ATTEMPT_ID.fullmatch(attempt_id):
        raise HTTPException(404, "Unknown attempt")
    row = controller.store.lane_attempt(attempt_id)
    if row is None:
        raise HTTPException(404, "Unknown attempt")
    try:
        checks = json.loads(row["checks"])
    except ValueError:
        checks = []
    secrets = redaction_values(
        controller.secrets(row["repo"], "ci"), controller.secrets(row["repo"], "review")
    )
    folder = controller.root / "lanes"
    path = folder / attempt_id / "agent.log"
    readable = path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(folder.resolve())
    attempt = {
        **row,
        "summary": redact(row["summary"] or "", secrets),
        "checks": checks if isinstance(checks, list) else [],
        **precedent_count(folder / attempt_id / "result.json"),
    }
    if not with_log:
        return {**attempt, "log_bytes": path.stat().st_size if readable else 0}
    return {**attempt, "log": bounded_log(path, secrets) if readable else ""}


def precedent_count(path) -> dict:
    """How many earlier failures the attempt had, and whether its agent was given them
    (``on``) or not (``shadow``); nothing when the attempt did not look for any."""
    try:
        result = json.loads(path.read_text())
        mode, ids = result["precedents"], result["precedent_ids"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if mode not in ("shadow", "on") or not isinstance(ids, list):
        return {}
    return {"precedents": {"mode": mode, "count": len(ids)}}


def bounded_log(path, secrets: list[str]) -> str:
    """The redacted end of a log, at most ``ATTEMPT_LOG_BYTES`` plus a marker. When cut,
    the first partial line is dropped too, so no secret is shown in part."""
    with path.open("rb") as stream:
        stream.seek(0, 2)
        size = stream.tell()
        stream.seek(max(0, size - ATTEMPT_LOG_BYTES))
        data = stream.read(ATTEMPT_LOG_BYTES)
    cut = size > ATTEMPT_LOG_BYTES
    text = redact(data.decode(errors="replace"), secrets)
    while len(text.encode()) > ATTEMPT_LOG_BYTES:
        text, cut = text.encode()[-ATTEMPT_LOG_BYTES:].decode(errors="ignore"), True
    if cut:
        text = text.split("\n", 1)[1] if "\n" in text else ""
        return ATTEMPT_LOG_CUT + text
    return text
