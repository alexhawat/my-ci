"""Versioned HTTP API for autonomous agents."""

from __future__ import annotations

import re
from typing import Annotated, Any, cast

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from localci.agent_service import AgentService
from localci.agent_tokens import AgentTokenStore, AuditAction, VerifiedToken

# The two body-carrying editor routes refuse a request larger than this (D9).
MAX_AGENT_BODY_BYTES = 1024 * 1024
BODY_TOO_LARGE = "The request body is larger than 1 MiB"


class AgentRepoPatch(BaseModel):
    enabled: bool | None = None
    review: bool | None = None


def _require_addon(addon_enabled):
    def _check() -> None:
        if not addon_enabled():
            raise HTTPException(404, "Agent access is disabled")

    return _check


def _bearer(authorization: Annotated[str | None, Header()] = None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Bearer token required")
    return authorization[7:].strip()


def register_agent_api(main_app, controller, token_store: AgentTokenStore, *, addon_enabled) -> None:
    router = APIRouter(dependencies=[Depends(_require_addon(addon_enabled))])

    async def require_token(raw: str = Depends(_bearer)) -> VerifiedToken:
        verified = await token_store.verify_async(raw)
        if not verified:
            token_store.audit("anonymous", "denied", "api", "invalid token")
            raise HTTPException(401, "Invalid or expired token")
        return verified

    def service(token: VerifiedToken = Depends(require_token)) -> AgentService:
        return AgentService(controller, token.scopes, actor=f"agent:{token.id}")

    def audit(token: VerifiedToken, request: Request, action: AuditAction, detail: str = "") -> None:
        token_store.audit(token.id, action, request.url.path, detail)

    # Imported here, not at module import: ``localci.app`` imports this module before its
    # own ``RepoConfig`` exists, and the editor API reads that class at import time.
    from localci.editor_api import (
        EditorError,
        mergecraft_enabled,
        mergecraft_gate,
        render_editor_error,
    )

    gate_mergecraft = mergecraft_gate(controller)

    async def refuse_large_body(request: Request) -> None:
        """Refuse a request body over 1 MiB on the two body-carrying routes (D9)."""
        if len(await request.body()) > MAX_AGENT_BODY_BYTES:
            raise EditorError(413, "too-large", BODY_TOO_LARGE)

    @router.get("/editor", dependencies=[Depends(gate_mergecraft)])
    def editor_status(
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.editor_status()

    @router.get("/editor/repos", dependencies=[Depends(gate_mergecraft)])
    def editor_repos(
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return svc.editor_repos()

    @router.get("/editor/repos/{owner}/{repo}", dependencies=[Depends(gate_mergecraft)])
    async def editor_load(
        owner: str,
        repo: str,
        request: Request,
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        return await svc.get_review_pipeline(f"{owner}/{repo}")

    @router.post("/editor/repos/{owner}/{repo}/effective", dependencies=[Depends(gate_mergecraft)])
    async def editor_effective(
        owner: str,
        repo: str,
        request: Request,
        payload: Any = Body(default=None),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "read")
        await refuse_large_body(request)
        return await svc.effective_review(f"{owner}/{repo}", payload)

    @router.put("/editor/repos/{owner}/{repo}/review", dependencies=[Depends(gate_mergecraft)])
    async def editor_save(
        owner: str,
        repo: str,
        request: Request,
        payload: Any = Body(default=None),
        svc: AgentService = Depends(service),
        token: VerifiedToken = Depends(require_token),
    ):
        audit(token, request, "write", "review pipeline")
        await refuse_large_body(request)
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

    @agent_app.middleware("http")
    async def gate_addons(request: Request, call_next):
        """Off means absent before FastAPI parses a body (D3).

        A router dependency runs after the request body is read, so a malformed body
        would answer 422 from an absent surface; this middleware keeps both add-ons'
        404 the same shape as an unknown path.
        """
        if not addon_enabled():
            return JSONResponse({"detail": "Agent access is disabled"}, status_code=404)
        path = request.scope.get("path", "")
        if (path.startswith("/editor") or path.startswith("/api/agent/v1/editor")) and not mergecraft_enabled(
            controller
        ):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return await call_next(request)

    agent_app.include_router(router)
    # FastAPI's handler union is invariant on the exception parameter; the function is
    # exactly this exception's handler, as the dashboard app registers it.
    agent_app.add_exception_handler(EditorError, cast(Any, render_editor_error))
    main_app.mount("/api/agent/v1", agent_app)
