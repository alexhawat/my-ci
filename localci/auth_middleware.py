"""Request guards for optional dashboard login."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from localci.agent_tokens import parse_agent_token, token_store_from_controller
from localci.auth_session import csrf_valid, session_from_request

if TYPE_CHECKING:
    from localci.auth_service import AuthService


def _agent_path(path: str) -> bool:
    return path.startswith("/api/agent/") or path.startswith("/agent/mcp")


def _public_auth_path(path: str) -> bool:
    return (
        path == "/healthz"
        or path.startswith("/static/")
        or path.startswith("/auth/")
        or path.startswith("/webhooks/")
    )


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept


async def enforce_dashboard_access(
    request: Request,
    *,
    controller,
    auth: AuthService | None,
    addon_enabled,
) -> Response | None:
    path = request.url.path
    if _public_auth_path(path):
        return None

    if _agent_path(path):
        if not addon_enabled():
            return JSONResponse({"detail": "Agent access is disabled"}, status_code=404)
        if auth is not None:
            authorization = request.headers.get("authorization", "")
            if authorization.lower().startswith("bearer "):
                raw = authorization[7:].strip()
                if parse_agent_token(raw):
                    token_store = token_store_from_controller(controller)
                    if await token_store.verify_async(raw):
                        return None
        else:
            return None

    if auth is None:
        expected = os.environ.get("LOCALCI_TAILSCALE_LOGIN", "")
        if not expected or request.headers.get("tailscale-user-login", "").casefold() != expected.casefold():
            return JSONResponse(
                {"detail": "Open this dashboard through its private Tailscale HTTPS URL"},
                status_code=403,
            )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("origin", "").rstrip("/") != controller.base_url:
                return JSONResponse({"detail": "Invalid request origin"}, status_code=403)
        return None

    session = session_from_request(request, auth.config, auth.store)
    if session is None:
        if _wants_html(request) and request.method in {"GET", "HEAD"}:
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(f"/auth/login?next={target}", status_code=302)
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    if (
        request.method not in {"GET", "HEAD", "OPTIONS"}
        and not _agent_path(path)
        and not path.startswith("/webhooks/")
    ):
        if not csrf_valid(request, session):
            return JSONResponse({"detail": "Invalid CSRF token"}, status_code=403)
        origin = request.headers.get("origin", "").rstrip("/")
        if origin and origin != controller.base_url:
            return JSONResponse({"detail": "Invalid request origin"}, status_code=403)

    request.state.auth_session = session
    return None
