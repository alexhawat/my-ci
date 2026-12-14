"""Compact GitHub PR check snapshots for the dashboard decision lane."""

from __future__ import annotations

import time


def compact_github_checks(data: dict, *, saved: float | None = None) -> dict[int, dict]:
    saved = saved if saved is not None else time.time()
    prs: dict[int, dict] = {}
    for number, node in (data.get("prs") or {}).items():
        if not isinstance(node, dict):
            continue
        reviews = [
            {
                "state": item.get("state") or "",
                "commit": ((item.get("commit") or {}).get("oid") or ""),
            }
            for item in (node.get("latestReviews") or {}).get("nodes") or []
            if item
        ]
        prs[int(number)] = {
            "head": node.get("headRefOid") or "",
            "review_decision": node.get("reviewDecision") or "",
            "latest_reviews": reviews,
            "updated": saved,
        }
    return prs
