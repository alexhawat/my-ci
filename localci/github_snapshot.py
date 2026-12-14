"""Compact GitHub PR check snapshots for the dashboard decision lane."""

from __future__ import annotations

import time
from datetime import datetime


def github_unix(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def decision_waiting_since(node: dict, *, head: str, review_decision: str) -> float | None:
    """Unix time when the current GitHub decision state began, for age ranking."""
    if review_decision == "REVIEW_REQUIRED":
        return github_unix(node.get("updatedAt"))
    if review_decision != "CHANGES_REQUESTED":
        return None
    stale_times = []
    for item in (node.get("latestReviews") or {}).get("nodes") or []:
        if not item or (item.get("state") or "") != "CHANGES_REQUESTED":
            continue
        commit = (item.get("commit") or {}).get("oid") or ""
        if commit and commit != head:
            submitted = github_unix(item.get("submittedAt"))
            if submitted is not None:
                stale_times.append(submitted)
    return max(stale_times) if stale_times else None


def compact_github_checks(data: dict, *, saved: float | None = None) -> dict[int, dict]:
    saved = saved if saved is not None else time.time()
    prs: dict[int, dict] = {}
    for number, node in (data.get("prs") or {}).items():
        if not isinstance(node, dict):
            continue
        head = node.get("headRefOid") or ""
        review_decision = node.get("reviewDecision") or ""
        reviews = [
            {
                "state": item.get("state") or "",
                "commit": ((item.get("commit") or {}).get("oid") or ""),
                "submitted_at": github_unix(item.get("submittedAt")),
            }
            for item in (node.get("latestReviews") or {}).get("nodes") or []
            if item
        ]
        waiting = decision_waiting_since(node, head=head, review_decision=review_decision)
        prs[int(number)] = {
            "head": head,
            "review_decision": review_decision,
            "draft": bool(node.get("isDraft")),
            "latest_reviews": reviews,
            "waiting_since": waiting,
        }
    return prs
