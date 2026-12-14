"""Rank pull requests and runs that need a human operator decision."""

from __future__ import annotations

import re
from typing import Any, Literal

from localci.review_evidence import SEVERITY_RANK

DecisionKind = Literal[
    "mergecraft_blocking",
    "retry_exhausted",
    "bot_approval",
    "approval_waiting",
    "stale_changes_requested",
]

_BLOCKING_RE = re.compile(r"(\d+) of \d+ findings meet failure threshold", re.I)
_AGE_CAP_SECONDS = 7 * 24 * 3600


def _mergecraft_step(steps: list[dict]) -> dict | None:
    return next((s for s in steps if s.get("name") == "mergeCraft"), None)


def mergecraft_blocking(step: dict | None) -> tuple[bool, int]:
    """Whether mergeCraft blocks merging and the highest severity rank among blocking findings."""
    if not step:
        return False, 0
    state = step.get("state") or ""
    threshold = str(step.get("review_failure_threshold") or "major").casefold()
    threshold_rank = SEVERITY_RANK.get(threshold, SEVERITY_RANK["major"])
    message = str(step.get("message") or "")
    match = _BLOCKING_RE.search(message)
    if state in {"failure", "error", "blocked"}:
        if match:
            blocking = int(match.group(1))
            return blocking > 0, threshold_rank if blocking else 0
        if state == "blocked":
            return True, threshold_rank
        return True, threshold_rank
    if match and int(match.group(1)) > 0:
        return True, threshold_rank
    return False, 0


def stale_changes_requested(github: dict, head: str) -> bool:
    if (github.get("review_decision") or "") != "CHANGES_REQUESTED":
        return False
    reviews = (github.get("latest_reviews") or []) if isinstance(github.get("latest_reviews"), list) else []
    blocking = [
        review
        for review in reviews
        if isinstance(review, dict)
        and (review.get("state") or "") == "CHANGES_REQUESTED"
        and (review.get("commit") or "") == head
    ]
    if blocking:
        return False
    return True


def score_decision(*, merge_blocked: bool, severity_rank: int, age_seconds: float) -> float:
    """Higher scores surface first. Blocking dominates, then severity, then age."""
    age = min(max(age_seconds, 0.0), _AGE_CAP_SECONDS) / 3600.0
    blocked = 1000.0 if merge_blocked else 0.0
    return blocked + severity_rank * 100.0 + age


def collect_decisions(
    *,
    latest_runs: list[dict],
    pr_heads: dict[tuple[str, int], str],
    pr_titles: dict[tuple[str, int], str],
    pr_merged: set[tuple[str, int]],
    pr_paused: set[tuple[str, int]],
    github_by_pr: dict[tuple[str, int], dict],
    now: float,
) -> list[dict[str, Any]]:
    """Build decision rows from dashboard state inputs."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()

    def add(
        repo: str,
        number: int,
        *,
        kind: DecisionKind,
        reason: str,
        merge_blocked: bool,
        severity_rank: int,
        age_seconds: float,
        run_id: str | None,
        href: str,
    ):
        key = (repo, number)
        if key in seen or key in pr_merged or key in pr_paused:
            return
        seen.add(key)
        title = pr_titles.get(key, f"Pull request #{number}")
        score = score_decision(
            merge_blocked=merge_blocked, severity_rank=severity_rank, age_seconds=age_seconds
        )
        items.append(
            {
                "id": f"{repo}#{number}:{kind}",
                "repo": repo,
                "pr": number,
                "title": title,
                "kind": kind,
                "reason": reason,
                "score": score,
                "age_seconds": age_seconds,
                "href": href,
                "run_id": run_id,
            }
        )

    for run in latest_runs:
        repo, number = run["repo"], run["pr"]
        key = (repo, number)
        head = pr_heads.get(key)
        if not head or run.get("head") != head:
            continue
        age = max(0.0, now - float(run.get("finished") or run.get("created") or now))
        steps = run.get("steps") or []
        mc = _mergecraft_step(steps)
        blocking, severity = mergecraft_blocking(mc)
        if blocking:
            add(
                repo,
                number,
                kind="mergecraft_blocking",
                reason="mergeCraft review has blocking findings",
                merge_blocked=True,
                severity_rank=severity,
                age_seconds=age,
                run_id=run["id"],
                href=f"/?view=overview&run={run['id']}",
            )
            continue
        if run.get("retry_limit_reached") and run.get("state") in {"failure", "error", "blocked"}:
            add(
                repo,
                number,
                kind="retry_exhausted",
                reason="Fix loop reached the retry cap for this revision",
                merge_blocked=True,
                severity_rank=severity,
                age_seconds=age,
                run_id=run["id"],
                href=f"/?view=overview&run={run['id']}",
            )
            continue
        if run.get("state") == "blocked" and run.get("end_reason") == "awaiting_approval":
            add(
                repo,
                number,
                kind="bot_approval",
                reason="Bot-authored pull request awaiting operator approval",
                merge_blocked=True,
                severity_rank=0,
                age_seconds=age,
                run_id=run["id"],
                href=f"/?view=overview&run={run['id']}",
            )

    for key, github in github_by_pr.items():
        if key in seen or key in pr_merged or key in pr_paused:
            continue
        repo, number = key
        head = pr_heads.get(key) or github.get("head") or ""
        if github.get("head") and github.get("head") != head:
            continue
        updated = float(github.get("updated") or now)
        age = max(0.0, now - updated)
        pr_href = f"https://github.com/{repo}/pull/{number}"
        decision = github.get("review_decision") or ""
        if decision == "REVIEW_REQUIRED":
            add(
                repo,
                number,
                kind="approval_waiting",
                reason="GitHub is waiting for a required approval",
                merge_blocked=True,
                severity_rank=0,
                age_seconds=age,
                run_id=None,
                href=pr_href,
            )
        elif stale_changes_requested(github, head):
            add(
                repo,
                number,
                kind="stale_changes_requested",
                reason="A changes-requested review applies to an older commit",
                merge_blocked=True,
                severity_rank=SEVERITY_RANK["major"],
                age_seconds=age,
                run_id=None,
                href=pr_href,
            )

    return rank_decisions(items)


def rank_decisions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda row: (-row["score"], row["repo"].casefold(), row["pr"]),
    )
