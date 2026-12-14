"""Rank pull requests and runs that need a human operator decision."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from localci.github_snapshot import GITHUB_CHECKS_SNAPSHOT_MAX_AGE_SECONDS
from localci.review_evidence import SEVERITY_RANK

DecisionKind = Literal[
    "mergecraft_blocking",
    "retry_exhausted",
    "inconclusive_run",
    "bot_approval",
    "approval_waiting",
    "stale_changes_requested",
]

AgentDecisionKind = Literal[
    "blocking-findings",
    "past-fix-retry-cap",
    "stale-review",
    "inconclusive-run",
]

AGENT_KIND_MAP: dict[DecisionKind, AgentDecisionKind] = {
    "mergecraft_blocking": "blocking-findings",
    "retry_exhausted": "past-fix-retry-cap",
    "stale_changes_requested": "stale-review",
    "inconclusive_run": "inconclusive-run",
}

SEVERITY_LABELS = ("Trivial", "Minor", "Major", "Critical")
_AGENT_ITEM_LIMIT = 500

_BLOCKING_RE = re.compile(r"(\d+) of \d+ findings meet failure threshold", re.I)
_AGE_CAP_SECONDS = 7 * 24 * 3600
SNAPSHOT_MAX_AGE_SECONDS = GITHUB_CHECKS_SNAPSHOT_MAX_AGE_SECONDS


def _mergecraft_step(steps: list[dict]) -> dict | None:
    return next((s for s in steps if s.get("name") == "mergeCraft"), None)


def mergecraft_blocking(step: dict | None) -> tuple[bool, int]:
    """Whether mergeCraft blocks merging and the highest severity rank among blocking findings."""
    if not step:
        return False, 0
    match = _BLOCKING_RE.search(str(step.get("message") or ""))
    if not match or int(match.group(1)) <= 0:
        return False, 0
    threshold = str(step.get("review_failure_threshold") or "major").casefold()
    threshold_rank = SEVERITY_RANK.get(threshold, SEVERITY_RANK["major"])
    return True, threshold_rank


def mergecraft_inconclusive(step: dict | None) -> bool:
    """mergeCraft ended without a blocking threshold failure (human may need to decide)."""
    if not step:
        return False
    blocking, _ = mergecraft_blocking(step)
    if blocking:
        return False
    state = step.get("state") or ""
    if state in {"blocked", "error"}:
        return True
    if state == "failure":
        return _BLOCKING_RE.search(str(step.get("message") or "")) is None
    return False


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
    stale_older = [
        review
        for review in reviews
        if isinstance(review, dict)
        and (review.get("state") or "") == "CHANGES_REQUESTED"
        and (review.get("commit") or "")
        and (review.get("commit") or "") != head
    ]
    return bool(stale_older)


def github_waiting_age(github: dict, *, now: float) -> float:
    since = github.get("waiting_since")
    if since is None:
        return 0.0
    return max(0.0, now - float(since))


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
    pr_drafts: set[tuple[str, int]] | None = None,
    pr_authors: dict[tuple[str, int], str] | None = None,
    operator_login: str | None = None,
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
                "merge_blocked": merge_blocked,
                "severity_rank": severity_rank,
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
        if mergecraft_inconclusive(mc):
            add(
                repo,
                number,
                kind="inconclusive_run",
                reason="mergeCraft review did not reach a conclusive pass or blocking failure",
                merge_blocked=True,
                severity_rank=0,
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

    drafts = pr_drafts or set()
    for key, github in github_by_pr.items():
        if key in seen or key in pr_merged or key in pr_paused:
            continue
        repo, number = key
        head = pr_heads.get(key)
        if not head or (github.get("head") and github.get("head") != head):
            continue
        age = github_waiting_age(github, now=now)
        pr_href = f"https://github.com/{repo}/pull/{number}"
        decision = github.get("review_decision") or ""
        if decision == "REVIEW_REQUIRED":
            if key in drafts or github.get("draft"):
                continue
            if operator_login:
                author = (pr_authors or {}).get(key, "").casefold()
                if author != operator_login.casefold():
                    continue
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


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def highest_severity_label(severity_rank: int) -> str | None:
    if severity_rank <= 0:
        return None
    if severity_rank >= len(SEVERITY_LABELS):
        return "Critical"
    return SEVERITY_LABELS[severity_rank]


class AgentDecisionItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(min_length=3, max_length=200)
    number: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=500)
    url: str = Field(max_length=2000)
    ageSeconds: int = Field(ge=0)
    mergeBlocked: bool
    highestSeverity: Literal["Critical", "Major", "Minor", "Trivial"] | None
    kind: AgentDecisionKind
    summary: str = Field(min_length=1, max_length=2000)

    @field_validator("repo")
    @classmethod
    def owner_name(cls, value: str) -> str:
        owner, _, name = value.partition("/")
        if not owner or not name or "/" in name:
            raise ValueError("repo must be owner/name")
        return value

    @field_validator("url")
    @classmethod
    def https_only(cls, value: str) -> str:
        if not value.startswith("https://"):
            raise ValueError("url must be https")
        return value


class AgentDecisionsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AgentDecisionItem]


def agent_decisions_response(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate and return the mergeCraft friend payload."""
    return AgentDecisionsResponse.model_validate(agent_decision_items(items)).model_dump()


def agent_decision_items(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """mergeCraft friend UI shape: ``{"items": [...]}`` only (spec mergeCraft #1729)."""
    exported: list[dict[str, Any]] = []
    for row in items:
        kind = AGENT_KIND_MAP.get(row["kind"])
        if not kind:
            continue
        repo, number = row["repo"], row["pr"]
        exported.append(
            {
                "repo": repo,
                "number": number,
                "title": _clip(row.get("title") or f"Pull request #{number}", 500),
                "url": f"https://github.com/{repo}/pull/{number}",
                "ageSeconds": int(max(0, round(float(row.get("age_seconds") or 0)))),
                "mergeBlocked": bool(row.get("merge_blocked")),
                "highestSeverity": highest_severity_label(int(row.get("severity_rank") or 0)),
                "kind": kind,
                "summary": _clip(row.get("reason") or kind, 2000),
            }
        )
        if len(exported) >= _AGENT_ITEM_LIMIT:
            break
    return {"items": exported}


def list_ranked_decisions(store, *, now: float | None = None) -> list[dict[str, Any]]:
    """Ranked dashboard decisions from the store (shared by state and the agent API)."""
    import time

    from localci.dashboard import enrich_run
    from localci.store import DASHBOARD_LATEST_RUNS

    now = now if now is not None else time.time()
    pr_execution = store.dashboard_pr_execution()
    latest_rows = store.rows(DASHBOARD_LATEST_RUNS)
    runs = store.rows("SELECT * FROM runs ORDER BY created DESC,rowid DESC LIMIT 100")

    def dashboard_run(run: dict) -> dict:
        return enrich_run(run, store, pr_execution=pr_execution.get((run["repo"], run["pr"])))

    recent = {run["id"]: dashboard_run(dict(run)) for run in runs}
    latest = [recent[run["id"]] if run["id"] in recent else dashboard_run(dict(run)) for run in latest_rows]
    merged = {
        (row["repo"], row["number"])
        for row in store.rows("SELECT repo,number FROM dashboard_pr_status WHERE merged=1")
    }
    pr_heads: dict[tuple[str, int], str] = {}
    pr_titles: dict[tuple[str, int], str] = {}
    pr_paused: set[tuple[str, int]] = set()
    for row in store.rows("SELECT name,enabled,config FROM repos"):
        config = json.loads(row["config"])
        if not (row["enabled"] or config.get("watch_only")):
            continue
        for pr_row in store.rows("SELECT number,data FROM prs WHERE repo=?", (row["name"],)):
            pr = json.loads(pr_row["data"])
            key = (row["name"], pr_row["number"])
            pr_heads[key] = pr["head"]["sha"]
            pr_titles[key] = pr.get("title") or f"Pull request #{pr_row['number']}"
            if pr_execution.get(key, {}).get("paused"):
                pr_paused.add(key)
    open_prs: set[tuple[str, int]] = set()
    pr_drafts: set[tuple[str, int]] = set()
    pr_authors: dict[tuple[str, int], str] = {}
    operator_login: str | None = None
    status_rows = store.rows("SELECT value FROM settings WHERE key='worker_status'")
    if status_rows:
        operator_login = (json.loads(status_rows[0]["value"]) or {}).get("login") or None
    for row in store.rows("SELECT repo,number,data FROM prs"):
        pr = json.loads(row["data"])
        key = (row["repo"], row["number"])
        open_prs.add(key)
        if pr.get("draft"):
            pr_drafts.add(key)
        pr_authors[key] = (pr.get("user") or {}).get("login") or ""
        pr_titles.setdefault(key, pr.get("title") or f"Pull request #{row['number']}")
        pr_heads.setdefault(key, pr["head"]["sha"])
    watched = {
        row["name"]
        for row in store.rows("SELECT name,enabled,config FROM repos")
        if row["enabled"] or json.loads(row["config"]).get("watch_only")
    }
    github_by_pr: dict[tuple[str, int], dict] = {}
    for repo_name, snapshot in store.github_checks_snapshots().items():
        if repo_name not in watched:
            continue
        saved = float(snapshot.get("saved") or 0)
        if now - saved > SNAPSHOT_MAX_AGE_SECONDS:
            continue
        for number, github in (snapshot.get("prs") or {}).items():
            key = (repo_name, int(number))
            if key not in open_prs or not isinstance(github, dict):
                continue
            github_by_pr[key] = github
    return collect_decisions(
        latest_runs=latest,
        pr_heads=pr_heads,
        pr_titles=pr_titles,
        pr_merged=merged,
        pr_paused=pr_paused,
        github_by_pr=github_by_pr,
        now=now,
        pr_drafts=pr_drafts,
        pr_authors=pr_authors,
        operator_login=operator_login,
    )
