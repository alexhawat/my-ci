"""Dashboard settings, local workflow revisions, run evidence, and usage APIs."""

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Literal
from weakref import WeakValueDictionary

import httpx
from fastapi import HTTPException, Path, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from localci import failure_search, github_status, lane_operations, updater
from localci.auto_merge import PASSING, check_outcomes
from localci.dependency_cache import (
    purge_pending,
    repo_cache_size,
    request_purge,
    validate_repo_name,
)
from localci.failure_memory import request_delete
from localci.github import CHECK_NAME, LEGACY_CHECK_NAME, GitHubError
from localci.lane_operations import (
    lane_attempt,
    lanes_payload,
    request_lane_pr,
)
from localci.lanes import LaneSettings
from localci.log_context import log_context
from localci.log_timeline import SQLITE_MAX, parse_cursor, timeline
from localci.policy import (
    WORKFLOW_PATH_HELP,
    is_local_workflow,
    is_pr_workflow,
    valid_workflow_path,
    workflow,
)
from localci.results import check_summary
from localci.run_limits import fits_host
from localci.service_logs import (
    PREVIEW_BYTES,
    SERVICES,
    clean_output,
    export_run_logs,
    log_chunks,
    open_log,
    retained_logs,
)
from localci.timing_analytics import build_timing_payload

logger = logging.getLogger(__name__)

PR_TRIGGER_HELP = "my-ci runs workflows for pull requests; keep an on: pull_request trigger"


class ExecutionSettings(BaseModel):
    max_parallel_runs: int = Field(default=1, ge=1, le=16)
    cpus_per_run: int = Field(default=8, ge=1, le=24)
    memory_gb_per_run: int = Field(default=24, ge=2, le=96)
    paused: bool = False
    max_retries: int = Field(default=2, ge=0, le=5)


class AutoMergeSettings(BaseModel):
    interval_seconds: int = Field(default=60, ge=15, le=3600)


class WorkflowEdit(BaseModel):
    path: str
    content: str = Field(min_length=1, max_length=200000)
    source_ref: str = Field(max_length=200)
    expected_version: int = Field(default=0, ge=0)

    @field_validator("path")
    @classmethod
    def workflow_path(cls, value):
        if not valid_workflow_path(value):
            raise ValueError(WORKFLOW_PATH_HELP)
        return value


class MergeRequest(BaseModel):
    # The head commit the operator was shown; GitHub refuses the merge if it has changed.
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    method: Literal["merge", "squash", "rebase"]


CHECK_CONCLUSIONS = {
    "SUCCESS": "success",
    "FAILURE": "failure",
    "TIMED_OUT": "failure",
    "STARTUP_FAILURE": "failure",
    "CANCELLED": "cancelled",
    "ACTION_REQUIRED": "blocked",
}
STATUS_STATES = {"SUCCESS": "success", "FAILURE": "failure", "ERROR": "failure"}
CHECK_ORDER = ["failure", "running", "queued", "blocked", "cancelled", "success", "skipped"]
CHECK_LABELS = {"success": "passed", "failure": "failed"}


def github_checks(node: dict) -> dict:
    """Summarize GitHub's checks for one PR head, leaving out the ``my-ci`` result
    this service publishes itself (the my-ci column already shows it) and the
    ``local-ci`` result it published before the rename."""
    commits = (node.get("commits") or {}).get("nodes") or []
    commit = ((commits[0] or {}).get("commit") or {}) if commits else {}
    rollup = commit.get("statusCheckRollup")
    contexts = (rollup or {}).get("contexts") or {}
    checks = []
    actions_queued = False
    last_actions_failure = None
    for item in contexts.get("nodes") or []:
        if not item:
            continue
        if item.get("__typename") == "CheckRun":
            name, url = item.get("name") or "", item.get("detailsUrl") or ""
            workflow_run = (item.get("checkSuite") or {}).get("workflowRun") or {}
            workflow_name = (workflow_run.get("workflow") or {}).get("name")
            if item.get("status") == "COMPLETED":
                state = CHECK_CONCLUSIONS.get(item.get("conclusion") or "", "skipped")
            else:
                state = "running" if item.get("status") == "IN_PROGRESS" else "queued"
            if workflow_name and state == "failure" and item.get("completedAt"):
                last_actions_failure = max(last_actions_failure or "", item["completedAt"])
            if workflow_name and item.get("status") in {"QUEUED", "REQUESTED"}:
                actions_queued = True
            label = f"{workflow_name} / {name}" if workflow_name else name
        else:
            name, url = item.get("context") or "", item.get("targetUrl") or ""
            state, label = STATUS_STATES.get(item.get("state") or "", "running"), name
        if name in (CHECK_NAME, LEGACY_CHECK_NAME):
            continue
        checks.append({"name": label, "state": state, "url": url if url.startswith("https://") else ""})
    counts = {state: sum(c["state"] == state for c in checks) for state in CHECK_ORDER}
    checks.sort(key=lambda c: (CHECK_ORDER.index(c["state"]), c["name"].casefold()))
    # Readiness includes the published my-ci context, even for a watched repository.
    outcomes, complete = check_outcomes(node)
    states = {outcome for _, outcome in outcomes}
    if not commit.get("oid") or commit["oid"] != node.get("headRefOid"):
        head_checks = "unverified"
    elif states - PASSING - {"PENDING", "EXPECTED"}:
        head_checks = "failed"
    elif states & {"PENDING", "EXPECTED"}:
        head_checks = "pending"
    elif not complete or (states and not isinstance(contexts.get("totalCount"), int)):
        head_checks = "incomplete"
    elif "SUCCESS" in states:
        head_checks = "passed"
    else:
        head_checks = "no_pass"
    return {
        "head_checks": head_checks,
        "draft": node.get("isDraft"),
        "head": node.get("headRefOid", ""),
        "state": next((s for s in CHECK_ORDER if counts[s]), "none"),
        "summary": " · ".join(f"{counts[s]} {CHECK_LABELS.get(s, s)}" for s in CHECK_ORDER if counts[s]),
        "checks": checks,
        "actions_queued": actions_queued,
        "last_actions_failure": last_actions_failure,
        # More than one page of checks: the counts cover only the first 100.
        "truncated": (contexts.get("totalCount") or 0) > len(contexts.get("nodes") or []),
        "mergeable": node.get("mergeable") or "UNKNOWN",
        "merge_state": node.get("mergeStateStatus") or "UNKNOWN",
        "review_decision": node.get("reviewDecision") or "",
    }


def enrich_run(run: dict, store, *, pr_execution: dict | None = None) -> dict:
    result = {**run}
    pr_execution = pr_execution or {}
    snapshot = json.loads(result.pop("snapshot", "{}"))
    config = json.loads(result.pop("config", "{}"))
    result["steps"] = json.loads(result["steps"]) if isinstance(result["steps"], str) else result["steps"]
    result.update(
        checks_summary=check_summary(result["steps"]),
        pr_paused=bool(pr_execution.get("paused")),
        pr_github_actions_pending=bool(pr_execution.get("github_actions_pending")),
        github_auth=config.get("github_auth", "none"),
        title=snapshot.get("title", ""),
        branch=snapshot.get("head", {}).get("ref", ""),
        actor=snapshot.get("user", {}).get("login", ""),
        event="pull_request",
        workflow_sources=[
            {
                "path": p,
                "version": config.get("workflow_overrides", {}).get(p, {}).get("version"),
                "source_ref": config.get("workflow_overrides", {})
                .get(p, {})
                .get("source_ref", result["base"]),
            }
            for p in config.get("workflows", [])
        ],
        job_parallelism=config.get("job_parallelism", 1),
        review_timeout=config.get("review_timeout", 3000),
        review_failure_threshold=config.get("review_failure_threshold"),
        execution=config.get("execution", {}),
    )
    rows = store.rows("SELECT * FROM run_usage WHERE run_id=?", (run["id"],))
    result["usage"] = rows[0] if rows else None
    attempts = store.rows(
        "SELECT attempts AS total FROM revision_attempts WHERE repo=? AND pr=? AND head=? AND base=?",
        (run["repo"], run["pr"], run["head"], run["base"]),
    )[0]["total"]
    result["max_attempts"] = store.settings()["max_retries"] + 1
    result["retries_remaining"] = max(0, result["max_attempts"] - attempts)
    result["retry_limit_reached"] = result["retries_remaining"] == 0
    reporting = store.rows("SELECT value FROM settings WHERE key=?", (f"reporting:{run['repo']}",))
    result["reporting"] = json.loads(reporting[0]["value"]) if reporting else "Not published yet"
    return result


LogLevel = Literal["", "debug", "info", "success", "warning", "error"]


def register_dashboard(app, controller, repo_name, get_run):
    store = controller.store

    @app.get("/api/logs/runs")
    def log_runs(offset: int = Query(default=0, ge=0, le=2**63 - 1)):
        rows = store.rows(
            "SELECT id,repo,pr,attempt,created FROM runs WHERE started IS NOT NULL "
            "ORDER BY created DESC, rowid DESC LIMIT 51 OFFSET ?",
            (offset,),
        )
        return {"runs": rows[:50], "more": len(rows) > 50}

    @app.get("/api/logs/events")
    def log_events(
        source: Literal["all", "service", "dashboard", "worker", "update", "run"] = "all",
        before: str = Query(default="", max_length=100),
        run: str = Query(default="", pattern=r"^(?:[0-9a-f]{32})?$"),
        q: str = Query(default="", max_length=200),
        level: list[LogLevel] = Query(default=[]),
        exclude_level: list[LogLevel] = Query(default=[]),
        tag: str = Query(default="", max_length=100),
        repo: str = Query(default="", max_length=140),
        pr: int | None = Query(default=None, ge=1, le=SQLITE_MAX),
        attempt: int | None = Query(default=None, ge=1, le=SQLITE_MAX),
        merge: str = Query(default="", pattern=r"^[0-9a-fA-F]{0,64}$"),
    ):
        try:
            cursor = parse_cursor(before)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            token = controller.github.token()
        except (OSError, RuntimeError):
            token = ""
        return timeline(
            controller.root,
            store,
            source=source,
            cursor=cursor,
            run_id=run,
            query=q.strip(),
            levels=frozenset(v for v in level if v),
            excluded_levels=frozenset(exclude_level),
            tag=tag.strip(),
            repo=repo.strip(),
            pr=pr,
            attempt=attempt,
            merge=merge,
            redactions=[token],
        )

    def service_log_text(source: str, *, full: bool):
        texts = []
        truncated = False
        for service in SERVICES:
            if source not in ("all", service):
                continue
            try:
                text, partial = retained_logs(controller.root, service, full=full)
            except OSError:
                raise HTTPException(503, f"Unable to read retained {service} logs") from None
            if text:
                texts.append((service, text))
            truncated |= partial
        if source in ("all", "update"):
            update = updater.load(store)
            text = update.get("log") or update.get("error")
            if text:
                try:
                    token = controller.github.token()
                except (OSError, RuntimeError):
                    token = ""
                texts.append(("update", clean_output(text, [token])))
        output = "\n\n".join(
            f"=== {name.title()} ===\n{text}" if source == "all" else text for name, text in texts
        )
        return output, truncated

    @app.get("/api/logs")
    def system_logs(source: Literal["all", "dashboard", "worker", "update"] = "all", download: bool = False):
        output, truncated = service_log_text(source, full=download)
        if download:
            return PlainTextResponse(
                output,
                headers={"Content-Disposition": f'attachment; filename="my-ci-{source}-logs.log"'},
            )
        return {"text": output, "truncated": truncated}

    @app.get("/api/logs/export")
    def export_logs():
        output, _ = service_log_text("all", full=True)

        def runs():
            # Page by rowid so appends and retention cleanup cannot shift offsets.
            before = store.rows("SELECT COALESCE(MAX(rowid),0)+1 AS boundary FROM runs")[0]["boundary"]
            while rows := store.rows(
                "SELECT rowid,id,repo,pr,attempt FROM runs WHERE rowid<? AND started IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 100",
                (before,),
            ):
                yield from rows
                before = rows[-1]["rowid"]

        def sections():
            if output:
                yield output.encode()
            yield from export_run_logs(controller.root, runs())

        return StreamingResponse(
            sections(),
            media_type="text/plain",
            headers={"Content-Disposition": 'attachment; filename="my-ci-retained-logs.log"'},
        )

    @app.get("/api/runs/{rid}/reports")
    def run_reports(rid: str):
        return controller.reports(get_run(rid))

    # ------------------------------------------------------------------ failure memory
    # The records' text is CI output: every answer is the envelope of ``failure_search``.

    def similar_failures(**reference: str):
        try:
            return failure_search.find(controller, **reference)
        except failure_search.UnknownReference as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/runs/{rid}/similar-failures")
    def run_similar_failures(rid: str):
        return similar_failures(run_id=get_run(rid)["id"])

    @app.get("/api/lanes/attempts/{attempt_id}/similar-failures")
    def attempt_similar_failures(attempt_id: str):
        return similar_failures(attempt_id=attempt_id)

    @app.get("/api/failure-memory")
    def search_failures(
        q: str = Query(default="", max_length=failure_search.QUERY_CHARS),
        repo: str | None = None,
        workflow: str | None = None,
        signature: str | None = None,
        outcome: Literal["resolved", "unresolved"] | None = None,
        limit: int = 5,
    ):
        return failure_search.find(
            controller,
            text=q,
            repo=repo,
            workflow=workflow,
            signature=signature,
            outcome=outcome,
            limit=limit,
        )

    @app.delete("/api/repos/{owner}/{repo}/failure-memory")
    def delete_failures(owner: str, repo: str):
        request_delete(store, repo_name(owner, repo))
        controller.notify()
        return {"ok": True, "delete_pending": True}

    # Per repository: time of the last attempt, PRs, error of that attempt, time of the
    # last successful fetch.
    closed_cache: dict[str, tuple[float, list, str, float]] = {}
    closed_fetches: dict[str, asyncio.Task] = {}

    async def fetch_closed(name: str):
        previous = closed_cache.get(name)
        try:
            prs = await controller.github.pages(
                f"repos/{name}/pulls?state=closed&sort=updated&direction=desc",
                max_pages=2,
                truncate=True,  # Display only: the 200 most recently updated.
            )
        except (RuntimeError, httpx.HTTPError) as exc:
            # Keep what was shown before, and the time it was actually fetched.
            closed_cache[name] = (
                time.time(),
                previous[1] if previous else [],
                str(exc),
                previous[3] if previous else 0.0,
            )
        else:
            closed_cache[name] = (time.time(), prs, "", time.time())
        return closed_cache[name]

    async def closed_prs(name: str):
        cached = closed_cache.get(name)
        if cached and time.time() - cached[0] < 60:
            return cached
        # One request per repository at a time: simultaneous dashboard requests that find
        # the cache stale share it instead of each calling GitHub.
        task = closed_fetches.get(name)
        if task is None or task.done():
            task = closed_fetches[name] = asyncio.create_task(fetch_closed(name))
        return await asyncio.shield(task)

    # GitHub's own checks and mergeability per repository: time fetched, data, error.
    # Display only, like closed PRs; the executor never reads it.
    remote_cache: dict[str, tuple[float, dict, str]] = {}
    remote_fetches: dict[str, asyncio.Task] = {}

    async def fetch_remote(name: str):
        try:
            data = await controller.github.pull_request_checks(name)
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            previous = remote_cache.get(name)
            # A failed refresh must not leave stale checks looking current, or a merge
            # button enabled on them.
            remote_cache[name] = (
                time.time(),
                {"merge_methods": previous[1]["merge_methods"] if previous else [], "prs": {}},
                str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            )
        else:
            remote_cache[name] = (time.time(), data, "")
        return remote_cache[name]

    async def remote_prs(name: str):
        cached = remote_cache.get(name)
        if cached and time.time() - cached[0] < 20:
            return cached
        task = remote_fetches.get(name)
        if task is None or task.done():
            task = remote_fetches[name] = asyncio.create_task(fetch_remote(name))
        return await asyncio.shield(task)

    @app.get("/api/prs")
    async def pull_requests(state: Literal["open", "closed"] = "open"):
        errors = []
        synced = controller.status()["last_poll"]
        # Repositories that run checks locally and those that are only watched.
        watched = {repo["name"]: repo for repo in await asyncio.to_thread(store.watched_repos)}
        if state == "open":
            rows = [
                {**row, "error": watched[row["repo"]]["error"]}
                for row in await asyncio.to_thread(store.rows, "SELECT repo,number,data FROM prs")
                if row["repo"] in watched
            ]
            errors = [
                {"name": name, "error": repo["error"]} for name, repo in watched.items() if repo["error"]
            ]
        else:
            rows = []
            synced = time.time()
            # Display-only cache: never replace the executor's open-PR snapshot
            # or enqueue work while browsing closed/merged pull requests.
            names = list(watched)
            for name, cached in zip(names, await asyncio.gather(*map(closed_prs, names)), strict=True):
                # The oldest successful fetch, so a failed refresh does not look current.
                synced = min(synced, cached[3])
                if cached[2]:
                    errors.append({"name": name, "error": cached[2]})
                rows.extend(
                    {"repo": name, "number": pr["number"], "data": json.dumps(pr), "error": ""}
                    for pr in cached[1]
                )
        remote, github_errors = {}, []
        if state == "open":
            names = sorted({row["repo"] for row in rows})
            for name, cached in zip(names, await asyncio.gather(*map(remote_prs, names)), strict=True):
                remote[name] = cached[1]
                if cached[2]:
                    github_errors.append({"name": name, "error": cached[2]})
        latest_rows = await asyncio.to_thread(
            store.rows,
            """SELECT r.repo,r.pr,r.id,r.state,r.head,r.base,r.steps,r.created
            FROM runs r JOIN (SELECT id, ROW_NUMBER() OVER (
                PARTITION BY repo,pr ORDER BY created DESC,rowid DESC) AS position FROM runs
            ) ranked ON ranked.id=r.id WHERE ranked.position=1""",
        )
        latest_by_pr = {(r["repo"], r["pr"]): r for r in latest_rows}
        status_feed = await asyncio.to_thread(github_status.snapshot, store)
        failed_checks = {entry["name"] for entry in github_errors}
        execution = await asyncio.to_thread(store.dashboard_pr_execution)
        observations = {
            (r["repo"], r["number"], r["head"], r["base"], r["workflow"]): r["message"]
            for r in await asyncio.to_thread(store.rows, "SELECT * FROM backup_ci")
        }
        items = []
        for row in rows:
            pr = json.loads(row["data"])
            if pr.get("state") != state:
                continue
            latest = latest_by_pr.get((row["repo"], row["number"]))
            latest = dict(latest) if latest else None
            if latest:
                steps = json.loads(latest["steps"]) if isinstance(latest["steps"], str) else latest["steps"]
                latest["current"] = (latest["head"], latest["base"]) == (pr["head"]["sha"], pr["base"]["sha"])
                latest["checks_summary"] = check_summary(steps)
                review = next((s for s in steps if s.get("name") == "mergeCraft"), None)
                if review:
                    latest["mergecraft"] = {
                        "state": review.get("state"),
                        "non_blocking_findings": review.get("non_blocking_findings", 0),
                        "never_started": bool(review.get("never_started")),
                        "message": review.get("message") or "",
                    }
                latest.pop("steps")
            draft = bool(pr.get("draft"))
            node = remote.get(row["repo"], {}).get("prs", {}).get(row["number"])
            github = github_checks(node) if node else None
            if github:
                # The local snapshot can trail GitHub by one poll.
                github["current"] = github["head"] == pr["head"]["sha"]
                github["base_current"] = node.get("baseRefOid") == pr["base"]["sha"]
            fork = (pr["head"].get("repo") or {}).get("full_name") != row["repo"]
            watch_only = not watched[row["repo"]]["enabled"]
            controls = execution.get((row["repo"], row["number"]), {})
            paused = bool(controls.get("paused"))
            primary = json.loads(watched[row["repo"]]["config"]).get("backup_workflow")
            backup_message = observations.get(
                (row["repo"], row["number"], pr["head"]["sha"], pr["base"]["sha"], primary),
                "Backup CI · awaiting poll",
            )
            items.append(
                {
                    "repo": row["repo"],
                    "number": row["number"],
                    "title": pr.get("title", ""),
                    "url": f"https://github.com/{row['repo']}/pull/{row['number']}",
                    "author": (pr.get("user") or {}).get("login", ""),
                    "branch": pr["head"].get("ref", ""),
                    "base_branch": pr["base"].get("ref", ""),
                    "head": pr["head"]["sha"],
                    "state": state,
                    "merged": bool(pr.get("merged_at")),
                    "closed": pr.get("closed_at"),
                    "draft": draft,
                    "fork": fork,
                    "created": pr.get("created_at"),
                    "updated": pr.get("updated_at"),
                    "watch_only": watch_only,
                    "paused": paused,
                    "github_actions_pending": bool(controls.get("github_actions_pending")),
                    "ci_eligibility": "Closed — not scheduled"
                    if state == "closed"
                    else "Paused — not scheduled"
                    if paused
                    else "Watch only — not run locally"
                    if watch_only
                    else "Draft — not scheduled"
                    if draft
                    else "Fork — not scheduled"
                    if fork
                    else backup_message
                    if primary
                    else "Automatic CI",
                    "latest_run": latest,
                    "github": github,
                    "github_incident_notes": github_status.pr_impact(
                        status_feed, github, bool(row["error"] or row["repo"] in failed_checks)
                    )
                    if state == "open"
                    else [],
                    "merge_methods": remote.get(row["repo"], {}).get("merge_methods", []),
                    "sync_error": row["error"],
                }
            )
        items.sort(key=lambda p: (p["updated"] or "", p["repo"], p["number"]), reverse=True)
        return {
            "prs": items,
            "last_poll": synced,
            "state": state,
            "errors": errors,
            "github_errors": github_errors,
        }

    # A request holds a strong reference while waiting or applying the change.
    pr_execution_locks: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()

    @app.post("/api/repos/{owner}/{repo}/prs/{number}/pause")
    async def pause_pr(owner: str, repo: str, number: int = Path(gt=0, le=2**63 - 1)):
        return await set_pr_paused(owner, repo, number, paused=True)

    @app.post("/api/repos/{owner}/{repo}/prs/{number}/resume")
    async def resume_pr(owner: str, repo: str, number: int = Path(gt=0, le=2**63 - 1)):
        return await set_pr_paused(owner, repo, number, paused=False)

    async def set_pr_paused(owner: str, repo: str, number: int, *, paused: bool):
        name = await asyncio.to_thread(repo_name, owner, repo)
        async with pr_execution_locks.setdefault((name, number), asyncio.Lock()):
            config = json.loads((await asyncio.to_thread(store.repo, name))["config"])
            try:
                sync_actions = await asyncio.to_thread(
                    store.set_pr_paused,
                    name,
                    number,
                    paused=paused,
                    github_actions=bool(config.get("github_actions_pause")),
                )
            except KeyError:
                raise HTTPException(404, "Unknown pull request") from None
            controller.notify()
            result = None
            pending = sync_actions
            if sync_actions:
                try:
                    result = await controller.github.set_pull_request_actions_paused(
                        name, number, paused=paused
                    )
                except (GitHubError, RuntimeError, httpx.HTTPError, OSError) as exc:
                    result = {
                        "label_synced": False,
                        "cancellation_requests": 0,
                        "unverified_runs": 0,
                        "errors": [f"GitHub did not confirm workflow controls ({type(exc).__name__})"],
                    }
                pending = not result["label_synced"] or bool(result["errors"])
                if not pending:
                    await asyncio.to_thread(store.confirm_pr_actions_synced, name, number, paused=paused)
            safe_event_repo = name.replace("\r", "").replace("\n", "")
            safe_event_pr = str(int(number))
            logger.info(
                "%s local workflows for %s #%s%s",
                "Paused" if paused else "Resumed",
                safe_event_repo,
                safe_event_pr,
                " (GitHub Actions synchronization pending)" if pending else "",
                extra={
                    "event_tag": "pr-pause" if paused else "pr-resume",
                    "event_repo": safe_event_repo,
                    "event_pr": safe_event_pr,
                },
            )
            return {"paused": paused, "github_actions": result, "github_actions_pending": pending}

    @app.post("/api/repos/{owner}/{repo}/prs/{number}/merge")
    async def merge_pr(owner: str, repo: str, number: int, body: MergeRequest):
        name = repo_name(owner, repo)
        if name not in {r["name"] for r in await asyncio.to_thread(store.watched_repos)}:
            raise HTTPException(400, "Enable or watch the repository before merging its pull requests")
        try:
            result = await controller.github.merge(name, number, body.sha, body.method, interactive=True)
        except GitHubError as exc:
            # GitHub decides: branch protection, required checks and reviews all apply.
            detail = {
                403: "GitHub refused: the worker's GitHub login may not merge this pull request",
                404: "GitHub could not find this pull request, or the login cannot access it",
                405: "GitHub refused: the pull request is not mergeable (conflicts, required "
                "checks or reviews, a draft, or a merge method the repository does not allow)",
                409: "The pull request head changed since this page loaded; review it and try again",
                422: "GitHub rejected the merge request for this pull request",
            }.get(exc.status, str(exc))
            raise HTTPException(409 if exc.status in (405, 409, 422) else 502, detail) from None
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            # The outcome is unknown; the operator must check before trying again.
            raise HTTPException(
                502, f"GitHub did not confirm the merge ({type(exc).__name__}); check the pull request"
            ) from None
        if not (result or {}).get("merged"):
            raise HTTPException(502, "GitHub did not confirm the merge; check the pull request")
        logger.info(
            "GitHub confirmed the pull request merge",
            extra=log_context("merge", repo=name, pr=number, merge=result.get("sha") or ""),
        )
        # Show the result now; the executor's next poll replaces the snapshot and cancels
        # any run still active for the merged PR.
        await asyncio.to_thread(store.execute, "DELETE FROM prs WHERE repo=? AND number=?", (name, number))
        await asyncio.to_thread(store.record_dashboard_pr_status, name, number, True)
        remote_cache.pop(name, None)
        closed_cache.pop(name, None)
        controller.notify()
        return {"merged": True, "sha": result.get("sha", "")}

    @app.get("/api/execution")
    def execution():
        capacity = controller.status()["capacity"]
        return {"settings": store.settings(capacity), "capacity": capacity}

    @app.put("/api/execution")
    def save_execution(value: ExecutionSettings):
        capacity = controller.status()["capacity"]
        if not capacity:
            raise HTTPException(503, "Host capacity is not available yet")
        cpus_fit, memory_fits = fits_host(capacity, [value.model_dump()] * value.max_parallel_runs)
        if not cpus_fit:
            raise HTTPException(
                400, "Combined CPU limits must leave 2 host CPUs free. Reduce runs or CPUs per run."
            )
        if not memory_fits:
            raise HTTPException(400, "Combined memory limits must leave host memory free where possible.")
        store.save_settings(value.model_dump())
        return execution()

    @app.get("/api/auto-merge")
    def auto_merge():
        return {"settings": store.auto_merge_settings(), "results": store.auto_merge_results()}

    @app.put("/api/auto-merge")
    def save_auto_merge(value: AutoMergeSettings):
        # The worker reads it every second; the next pass starts on the new interval.
        store.save_auto_merge_settings(value.model_dump())
        return auto_merge()

    @app.get("/api/lanes")
    def lanes():
        return lanes_payload(store)

    @app.get("/api/lanes/settings")
    def lane_settings():
        return store.lane_settings()

    @app.put("/api/lanes/settings")
    def save_lane_settings(value: LaneSettings):
        # The worker reads it every second; the next pass starts on the new interval.
        store.save_lane_settings(value.model_dump())
        return store.lane_settings()

    # Pausing and resuming change only the lane's stored ``paused`` (a repository settings
    # save keeps it) and never call GitHub; the worker's next pass follows the flag.
    @app.post("/api/repos/{owner}/{repo}/lanes/{lane_id}/pause")
    def pause_lane(owner: str, repo: str, lane_id: str):
        return lane_operations.pause_lane(store, repo_name(owner, repo), lane_id)

    @app.post("/api/repos/{owner}/{repo}/lanes/{lane_id}/resume")
    def resume_lane(owner: str, repo: str, lane_id: str):
        return lane_operations.resume_lane(store, repo_name(owner, repo), lane_id)

    @app.post("/api/repos/{owner}/{repo}/lanes/{lane_id}/promote")
    def promote_lane(owner: str, repo: str, lane_id: str):
        # Only stored: the worker's next lane pass decides and acts (it alone writes to GitHub).
        return lane_operations.request_promotion(store, repo_name(owner, repo), lane_id)

    latest: dict[str | None, dict] = {}  # By branch; None is the latest published release.

    async def latest_candidate(branch: str | None, *, fresh=False) -> dict:
        known = latest.get(branch)
        if not fresh and known and time.time() - known["fetched"] < (300 if known.get("sha") else 60):
            return known.copy()
        value = await (latest_commit(branch) if branch else latest_release())
        latest[branch] = {**value, "fetched": time.time()}
        return latest[branch].copy()

    async def latest_commit(branch: str) -> dict:
        try:
            repo = updater.upstream()
            data = await controller.github.request("GET", f"repos/{repo}/commits/{branch}")
            value = {"repo": repo, "branch": branch, "sha": data["sha"]}
            updater.validate(value)
            when = datetime.fromisoformat(data["commit"]["committer"]["date"].replace("Z", "+00:00"))
            return {
                **value,
                "date": when.timestamp(),
                "url": f"https://github.com/{repo}/commit/{value['sha']}",
            }
        except (RuntimeError, httpx.HTTPError, KeyError, TypeError, ValueError, OSError, AttributeError):
            return {"error": f"Could not read the {branch} branch. Check the update repository."}

    async def latest_release() -> dict:
        try:
            repo = updater.upstream()
            data = await controller.github.request("GET", f"repos/{repo}/releases/latest")
            value = updater.release(data)
            when = datetime.fromisoformat(data["published_at"].replace("Z", "+00:00"))
            value.update(date=when.timestamp(), url=f"https://github.com/{repo}/releases/tag/{value['tag']}")
        except (RuntimeError, httpx.HTTPError, KeyError, TypeError, ValueError, OSError, AttributeError):
            value = {
                "error": "No verified release available. Check the update repository and release metadata."
            }
        return value

    def update_status() -> dict:
        worker = controller.status()
        running = store.rows("SELECT COUNT(*) AS n FROM runs WHERE state='running'")[0]["n"]
        unavailable = worker.get("update_unavailable", "The execution worker does not support updates yet.")
        if not worker["online"]:
            unavailable = "The execution worker is offline."
        elif not unavailable and worker.get("update_protocol") != updater.PROTOCOL:
            unavailable = "Upgrade the worker manually to enable updates."
        return {
            "current": worker.get("version") or updater.version(),
            "update": updater.load(store),
            "unavailable": unavailable,
            "active_runs": running,
        }

    @app.get("/api/update")
    async def get_update(branch: Literal["main", "test"] | None = None):
        status = await asyncio.to_thread(update_status)
        candidate = await latest_candidate(branch)
        return {**status, "latest": {k: v for k, v in candidate.items() if k != "fetched"}}

    @app.post("/api/update")
    async def request_update(request: Request, confirmation: dict | None = None):
        status = await asyncio.to_thread(update_status)
        if status["unavailable"]:
            raise HTTPException(400, status["unavailable"])
        if not confirmation:
            raise HTTPException(400, "Confirm the exact release or branch commit")
        branch = confirmation.get("branch")
        if branch is not None and branch not in updater.BRANCHES:
            raise HTTPException(400, "Updates are offered from the main and test branches only")
        release = await latest_candidate(branch, fresh=True)
        status = await asyncio.to_thread(update_status)
        fields = ("repo", "branch", "sha") if branch else ("repo", "tag", "sha", *updater.IMAGES)
        identity = {key: release.get(key) for key in fields}
        if (
            status["unavailable"]
            or not release.get("sha")
            or confirmation != {**identity, "from": status["current"]}
            or release["sha"] == status["current"]
        ):
            raise HTTPException(409, "The update or deployment changed. Refresh and confirm again.")
        value = {
            "release": identity,
            "state": "requested",
            "requested": time.time(),
            "requested_by": request.headers.get("tailscale-user-login", ""),
            "from": status["current"],
        }
        if not await asyncio.to_thread(
            updater.transition, store, (None, "succeeded", "failed", "cancelled"), value
        ):
            raise HTTPException(409, "An update is already pending or running")
        logger.info("Dashboard update requested", extra=log_context("update"))
        await asyncio.to_thread(controller.notify)
        return await asyncio.to_thread(update_status)

    @app.delete("/api/update")
    def cancel_update():
        state = updater.load(store)
        if not updater.transition(
            store, ("requested",), {**state, "state": "cancelled", "finished": time.time()}, state
        ):
            raise HTTPException(409, "Only an update that has not started can be cancelled")
        logger.info("Pending dashboard update cancelled", extra=log_context("update"))
        controller.notify()
        return update_status()

    @app.get("/api/repos/{owner}/{repo}/dependency-cache")
    def dependency_cache_status(owner: str, repo: str):
        name = repo_name(owner, repo)
        try:
            validate_repo_name(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        config = json.loads(store.repo(name)["config"])
        return {
            "enabled": bool(config.get("dependency_cache_enabled")),
            "bytes": repo_cache_size(controller.root, name),
            "purge_pending": purge_pending(store, name),
        }

    @app.delete("/api/repos/{owner}/{repo}/dependency-cache")
    def dependency_cache_purge(owner: str, repo: str):
        name = repo_name(owner, repo)
        try:
            validate_repo_name(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        request_purge(store, name)
        controller.notify()
        return {"ok": True, "purge_pending": True}

    @app.get("/api/repos/{owner}/{repo}/workflow")
    async def get_workflow(owner: str, repo: str, path: str, version: int | None = None):
        name = repo_name(owner, repo)
        if not valid_workflow_path(path):
            raise HTTPException(400, WORKFLOW_PATH_HELP)
        versions = store.rows(
            "SELECT version,source_ref,created,active FROM workflow_versions WHERE repo=? AND path=? ORDER BY version DESC",
            (name, path),
        )
        if version is not None:
            rows = store.rows(
                "SELECT * FROM workflow_versions WHERE repo=? AND path=? AND version=?", (name, path, version)
            )
            if not rows:
                raise HTTPException(404, "Unknown local workflow version")
            return {**rows[0], "versions": versions}
        active = store.rows(
            "SELECT * FROM workflow_versions WHERE repo=? AND path=? AND active=1", (name, path)
        )
        if active:
            return {**active[0], "versions": versions}
        if is_local_workflow(path):
            raise HTTPException(404, "This local workflow was deleted")
        data = json.loads(store.repo(name)["data"])
        commit = await controller.github.request("GET", f"repos/{name}/commits/{data['default_branch']}")
        try:
            content = await controller.github.content(name, path, commit["sha"])
        except GitHubError as exc:
            if exc.status != 404:
                raise
            raise HTTPException(404, f"{path} is not on {data['default_branch']}") from None
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, f"{path} is not a readable text file") from None
        return {
            "path": path,
            "content": content,
            "source_ref": commit["sha"],
            "version": 0,
            "versions": versions,
        }

    @app.put("/api/repos/{owner}/{repo}/workflow")
    def save_workflow(owner: str, repo: str, value: WorkflowEdit):
        name = repo_name(owner, repo)
        try:
            data = workflow(value.content)
            if not is_pr_workflow(data):
                raise ValueError(PR_TRIGGER_HELP)
        except Exception as exc:
            raise HTTPException(400, f"Invalid workflow: {exc}") from None
        # Serialize optimistic version check and write in the same DB transaction.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT version FROM workflow_versions WHERE repo=? AND path=? AND active=1",
                (name, value.path),
            ).fetchone()
            if current and not value.expected_version and is_local_workflow(value.path):
                raise HTTPException(
                    409, "A local workflow with this name already exists. Choose another name, or edit it."
                )
            if (current[0] if current else 0) != value.expected_version:
                raise HTTPException(409, "This workflow changed in another window. Reopen it before saving.")
            version = db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM workflow_versions WHERE repo=? AND path=?",
                (name, value.path),
            ).fetchone()[0]
            db.execute("UPDATE workflow_versions SET active=0 WHERE repo=? AND path=?", (name, value.path))
            db.execute(
                "INSERT INTO workflow_versions VALUES(?,?,?,?,?,?,1)",
                (name, value.path, version, value.content, value.source_ref, time.time()),
            )
        return {"version": version}

    @app.delete("/api/repos/{owner}/{repo}/workflow")
    def upstream_workflow(owner: str, repo: str, path: str):
        """Go back to the repository's file. A local-only workflow has none: it is deleted
        and unselected (its versions stay viewable in run history)."""
        name = repo_name(owner, repo)
        if not valid_workflow_path(path):
            raise HTTPException(400, WORKFLOW_PATH_HELP)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE workflow_versions SET active=0 WHERE repo=? AND path=?", (name, path))
            if is_local_workflow(path):
                config = json.loads(
                    db.execute("SELECT config FROM repos WHERE name=?", (name,)).fetchone()[0]
                )
                if path in config.get("workflows", []):
                    config["workflows"] = [p for p in config["workflows"] if p != path]
                    db.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), name))
        return {"ok": True}

    @app.get("/api/runs/{rid}")
    def run_detail(rid: str):
        run = get_run(rid)
        controls = store.dashboard_pr_execution().get((run["repo"], run["pr"]))
        return enrich_run(run, store, pr_execution=controls)

    @app.get("/api/runs/{rid}/events")
    def events(rid: str, level: Literal["all", "error"] = "all"):
        get_run(rid)
        rows = store.rows(
            "SELECT * FROM (SELECT id,timestamp,phase,job,level,message FROM run_events WHERE run_id=? AND (?='all' OR level=?) ORDER BY id DESC LIMIT 500) ORDER BY id",
            (rid, level, level),
        )
        return rows

    @app.get("/api/runs/{rid}/log")
    def log(rid: str):
        get_run(rid)
        path = controller.root / "logs" / f"{rid}.log"
        try:
            with open_log(path) as (stream, metadata):
                stream.seek(max(0, metadata.st_size - PREVIEW_BYTES))
                content = stream.read(PREVIEW_BYTES).decode(errors="replace")
        except FileNotFoundError:
            content = "Waiting for worker…"
        except OSError:
            raise HTTPException(404, "Retained run log is unavailable") from None
        return PlainTextResponse(content)

    @app.get("/api/runs/{rid}/download-log")
    def download_log(rid: str):
        get_run(rid)
        path = controller.root / "logs" / f"{rid}.log"

        def content():
            try:
                with open_log(path) as (stream, metadata):
                    yield from log_chunks(stream, metadata.st_size)
            except FileNotFoundError:
                yield "Waiting for worker…"
            except OSError:
                yield "Retained run log is unavailable"

        return StreamingResponse(
            content(),
            media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="my-ci-{rid}.log"'},
        )

    @app.get("/api/runs/{rid}/resources")
    def resources(rid: str):
        get_run(rid)
        return store.rows("SELECT * FROM resource_samples WHERE run_id=? ORDER BY timestamp", (rid,))

    @app.get("/api/analytics")
    def analytics(days: int = 30, repo: str | None = None):
        if days not in {1, 7, 14, 30, 90}:
            raise HTTPException(400, "Choose 1, 7, 14, 30, or 90 days")
        cutoff = time.time() - days * 86400
        usage_query = """SELECT u.*,r.started,r.finished,r.state AS current_state FROM run_usage u
                             LEFT JOIN runs r ON r.id=u.run_id WHERE u.created>=?"""
        usage_args: tuple = (cutoff,)
        if repo:
            usage_query += " AND u.repo=?"
            usage_args = (cutoff, repo)
        rows = store.rows(usage_query, usage_args)
        by_repo = {}
        daily = {}
        totals = {
            "runs": 0,
            "minutes": 0.0,
            "cpu_minutes": 0.0,
            "peak_memory_bytes": 0,
            "measured_runs": 0,
            "success": 0,
            "failure": 0,
        }
        for row in rows:
            seconds = row["duration_seconds"]
            if row["current_state"] == "running" and row["started"]:
                seconds = time.time() - row["started"]
            values = {
                "runs": 1,
                "minutes": seconds / 60,
                "cpu_minutes": row["cpu_seconds"] / 60,
                "peak_memory_bytes": row["peak_memory_bytes"],
                "measured_runs": int(row["samples"] > 0),
                "success": int((row["current_state"] or row["state"]) == "success"),
                "failure": int((row["current_state"] or row["state"]) in {"failure", "error", "blocked"}),
            }
            day = time.strftime("%Y-%m-%d", time.gmtime(row["created"]))
            for target in (
                totals,
                by_repo.setdefault(row["repo"], dict.fromkeys(totals, 0)),
                daily.setdefault(day, dict.fromkeys(totals, 0)),
            ):
                for key, value in values.items():
                    target[key] = (
                        max(target[key], value) if key == "peak_memory_bytes" else target[key] + value
                    )
        now = time.time()
        with store.connect() as db:
            timings = build_timing_payload(db, days=days, now=now, repo=repo)
        return {
            "days": days,
            "repo": repo,
            "totals": totals,
            "repositories": [{"repo": k, **v} for k, v in sorted(by_repo.items())],
            "daily": [{"day": k, **v} for k, v in sorted(daily.items())],
            "timings": timings,
            "measurement": "CPU time is estimated from Docker samples about every 5 seconds. Peak memory is sampled outer-container usage, including nested CI jobs. Short spikes and controller work are not included. Historical runs before this update have no resource measurements. Daily buckets use UTC.",
        }

    @app.get("/api/analytics/timings")
    def analytics_timings(days: int = 30, repo: str | None = None):
        if days not in {1, 7, 14, 30, 90}:
            raise HTTPException(400, "Choose 1, 7, 14, 30, or 90 days")
        now = time.time()
        with store.connect() as db:
            return build_timing_payload(db, days=days, now=now, repo=repo)

    # ------------------------------------------------------------------ lane controls
    # Requests the worker applies at the lane's next pass; none of these calls GitHub.

    @app.post("/api/repos/{owner}/{repo}/lanes/{lane_id}/prs/{number}/retry")
    def retry_lane_pr(owner: str, repo: str, lane_id: str, number: int = Path(gt=0, le=2**63 - 1)):
        return request_lane_pr(store, repo_name(owner, repo), lane_id, number, "retry")

    @app.post("/api/repos/{owner}/{repo}/lanes/{lane_id}/prs/{number}/release")
    def release_lane_pr(owner: str, repo: str, lane_id: str, number: int = Path(gt=0, le=2**63 - 1)):
        return request_lane_pr(store, repo_name(owner, repo), lane_id, number, "release")

    @app.get("/api/lanes/attempts/{attempt_id}")
    def get_lane_attempt(attempt_id: str):
        return lane_attempt(controller, attempt_id)
