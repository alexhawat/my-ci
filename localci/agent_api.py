"""Versioned HTTP API for autonomous agents."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel

from localci.agent_service import AgentService
from localci.agent_tokens import AgentTokenStore, AuditAction, VerifiedToken
from localci.failure_search import QUERY_CHARS

MOUNT = "/api/agent/v1"
EDITOR_MOUNT = f"{MOUNT}/editor"


class AgentRepoPatch(BaseModel):
    enabled: bool | None = None
    review: bool | None = None


def _bearer(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization[7:].strip()


async def audit_oversized_agent_request(request: Request, token_store: AgentTokenStore) -> None:
    """Preserve authenticated editor audit events when the parser never runs."""
    raw = _bearer(request.headers.get("authorization"))
    token = await token_store.verify_async(raw) if raw is not None else None
    if token is None:
        token_store.count_anonymous_denial()
        return
    path = request.url.path
    editor_repo = rf"{EDITOR_MOUNT}/repos/[^/]+/[^/]+"
    if request.method == "PUT" and re.fullmatch(editor_repo + "/review", path):
        token_store.audit(token.id, "write", path, "review pipeline")
    elif request.method == "POST" and re.fullmatch(editor_repo + "/effective", path):
        token_store.audit(token.id, "read", path)
    else:
        token_store.audit(token.id, "denied", path, "request too large")


def register_agent_api(main_app, controller, token_store: AgentTokenStore) -> None:
    router = APIRouter()

    async def require_token(authorization: Annotated[str | None, Header()] = None) -> VerifiedToken:
        raw = _bearer(authorization)
        if raw is None:
            token_store.count_anonymous_denial()
            raise HTTPException(401, "Bearer token required")
        verified = await token_store.verify_async(raw)
        if not verified:
            token_store.count_anonymous_denial()
            raise HTTPException(401, "Invalid or expired token")
        return verified

    def service(token: VerifiedToken = Depends(require_token)) -> AgentService:
        return AgentService(controller, token.scopes, actor=f"agent:{token.id}")

    def audit(token: VerifiedToken, request: Request, action: AuditAction, detail: str = "") -> None:
        token_store.audit(token.id, action, request.url.path, detail)

    # Imported here, not at module import: ``localci.app`` imports this module before its
    # own ``RepoConfig`` exists, and the editor API reads that class at import time.
    from localci.editor_api import EditorError, render_editor_error

    @router.get("/editor")
    async def editor_status(
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return await svc.editor_status()

    @router.get("/editor/decisions")
    def editor_decisions(
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.editor_decisions()

    @router.get("/editor/repos")
    def editor_repos(
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.editor_repos()

    @router.get("/editor/repos/{owner}/{repo}")
    async def editor_load(
        owner: str,
        repo: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return await svc.get_review_pipeline(f"{owner}/{repo}")

    @router.post("/editor/repos/{owner}/{repo}/effective")
    async def editor_effective(
        owner: str,
        repo: str,
        request: Request,
        payload: Any = Body(default=None),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return await svc.effective_review(f"{owner}/{repo}", payload)

    @router.put("/editor/repos/{owner}/{repo}/review")
    async def editor_save(
        owner: str,
        repo: str,
        request: Request,
        payload: Any = Body(default=None),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "review pipeline")
        return svc.set_review_pipeline(f"{owner}/{repo}", payload)

    @router.get("/repos")
    def list_repos(
        request: Request, svc: AgentService = Depends(service), token: VerifiedToken = Depends(require_token)
    ):
        audit(token, request, "read")
        return svc.list_repos()

    @router.get("/runs")
    def list_runs(
        request: Request,
        repo: str | None = None,
        state: str | None = None,
        limit: int = Query(50, ge=1, le=200),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.list_runs(repo=repo, state=state, limit=limit)

    @router.get("/runs/{run_id}")
    def get_run(
        run_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise HTTPException(404)
        audit(token, request, "read")
        return svc.get_run(run_id)

    @router.get("/runs/{run_id}/review")
    def get_review(
        run_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.get_review(run_id)

    @router.get("/runs/{run_id}/logs/meta")
    def logs_meta(
        run_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.logs_metadata(run_id)

    @router.get("/runs/{run_id}/logs")
    def run_logs(
        run_id: str,
        request: Request,
        offset: int = Query(0, ge=0),
        limit: int | None = Query(None, ge=1, le=131_072),
        tail: int | None = Query(None, ge=0, le=131_072),
        step: str | None = Query(None, min_length=1, max_length=260),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise HTTPException(404)
        audit(token, request, "read")
        return svc.get_run_log(run_id, offset=offset, limit=limit, tail=tail, step=step)

    @router.get("/analytics/timing")
    def analytics_timing(
        request: Request,
        repo: str | None = None,
        days: int = Query(30),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.get_timing_stats(repo=repo, days=days)

    @router.get("/analytics/slowest-steps")
    def analytics_slowest_steps(
        request: Request,
        repo: str | None = None,
        days: int = Query(30),
        limit: int = Query(10, ge=1, le=50),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.get_slowest_steps(repo=repo, days=days, limit=limit)

    @router.get("/queue")
    def queue(
        request: Request, svc: AgentService = Depends(service), token: VerifiedToken = Depends(require_token)
    ):
        audit(token, request, "read")
        return svc.queue_status()

    @router.post("/runs/{run_id}/retry")
    async def retry(
        run_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "retry")
        return await svc.rerun(run_id)

    @router.patch("/repos/{owner}/{repo}")
    def patch_repo(
        owner: str,
        repo: str,
        body: AgentRepoPatch,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "repo patch")
        return svc.set_repo_review(f"{owner}/{repo}", enabled=body.enabled, review=body.review)

    @router.get("/lanes")
    def list_lanes(
        request: Request, svc: AgentService = Depends(service), token: VerifiedToken = Depends(require_token)
    ):
        audit(token, request, "read")
        return svc.list_lanes()

    @router.get("/lanes/attempts/{attempt_id}")
    def get_lane_attempt(
        attempt_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.get_lane_attempt(attempt_id)

    @router.get("/failures/similar")
    def find_similar_failures(
        request: Request,
        run_id: str | None = None,
        attempt_id: str | None = None,
        query: str | None = Query(None, max_length=QUERY_CHARS),
        repo: str | None = None,
        workflow: str | None = None,
        outcome: Literal["resolved", "unresolved"] | None = None,
        limit: int = 5,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.find_similar_failures(
            run_id=run_id,
            attempt_id=attempt_id,
            query=query,
            repo=repo,
            workflow=workflow,
            outcome=outcome,
            limit=limit,
        )

    @router.post("/repos/{owner}/{repo}/lanes/{lane_id}/promote")
    def promote_lane(
        owner: str,
        repo: str,
        lane_id: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "lane promote")
        return svc.promote_lane(f"{owner}/{repo}", lane_id)

    @router.post("/repos/{owner}/{repo}/lanes/{lane_id}/prs/{number}/retry")
    def retry_lane_pr(
        owner: str,
        repo: str,
        lane_id: str,
        request: Request,
        number: int = Path(gt=0, le=2**63 - 1),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "lane retry")
        return svc.retry_lane_pr(f"{owner}/{repo}", lane_id, number)

    agent_app = FastAPI(
        title="my-ci Agent API",
        version="1.0.0",
        description="Tailnet-only programmatic access to my-ci. Authenticate with `Authorization: Bearer <token>`.",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    agent_app.include_router(router)
    # FastAPI's handler union is invariant on the exception parameter; the function is
    # exactly this exception's handler, as the dashboard app registers it.
    agent_app.add_exception_handler(EditorError, cast(Any, render_editor_error))
    main_app.mount(MOUNT, agent_app)
