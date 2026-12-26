"""Request guards for optional dashboard login."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from localci.agent_tokens import parse_agent_token, token_store_from_controller
from localci.auth_session import csrf_valid, session_from_request
from localci.editor_proxy import FRAME_PREFIX, STATIC_PREFIX

if TYPE_CHECKING:
    from localci.auth_service import AuthService

_PUBLIC_AUTH_PATHS = {
    "/auth/login",
    "/auth/signup",
    "/auth/signup/verify",
    "/auth/github",
    "/auth/github/callback",
}
_TAILSCALE_MESSAGE = "Open this dashboard through its private Tailscale HTTPS URL"


def _agent_path(path: str) -> bool:
    return path.startswith("/api/agent/") or path.startswith("/agent/mcp")


def _editor_path(path: str, prefixes: tuple[str, ...]) -> bool:
    """Whether the path belongs to the mergeCraft editor surface of either app."""
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept


def tailscale_login_required() -> str:
    return os.environ.get("LOCALCI_TAILSCALE_LOGIN", "").strip()


def tailscale_denied(request: Request) -> JSONResponse | None:
    expected = tailscale_login_required()
    if not expected:
        return None
    if request.headers.get("tailscale-user-login", "").casefold() != expected.casefold():
        return JSONResponse({"detail": _TAILSCALE_MESSAGE}, status_code=403)
    return None


def _editor_absent(controller, path: str, prefixes: tuple[str, ...]) -> JSONResponse | None:
    """The mergeCraft editor surface when its add-on is off: the unknown-path 404.

    Called only after a path has passed the same access checks an unknown path passes,
    so the answer, its status and the response headers cannot differ from that path.  It
    reads the add-on only for an editor path; every other request does no extra query.
    """
    if not _editor_path(path, prefixes):
        return None
    # Deferred: editor_api reads RepoConfig from localci.app, which imports this module.
    from localci.editor_api import mergecraft_enabled

    if mergecraft_enabled(controller):
        return None
    return JSONResponse({"detail": "Not Found"}, status_code=404)


async def enforce_dashboard_access(
    request: Request,
    *,
    controller,
    auth: AuthService | None,
    addon_enabled,
    editor_prefixes: tuple[str, ...],
) -> Response | None:
    path = request.scope["path"]
    if path == "/healthz":
        return None
    if auth is not None and (path.startswith("/static/") or path in _PUBLIC_AUTH_PATHS):
        denied = tailscale_denied(request)
        if denied is not None:
            return denied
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
                        return _editor_absent(controller, path, editor_prefixes)
        else:
            return _editor_absent(controller, path, editor_prefixes)

    if auth is None:
        if not tailscale_login_required():
            return JSONResponse({"detail": _TAILSCALE_MESSAGE}, status_code=403)
        denied = tailscale_denied(request)
        if denied is not None:
            return denied
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("origin", "").rstrip("/") != controller.base_url:
                return JSONResponse({"detail": "Invalid request origin"}, status_code=403)
        return _editor_absent(controller, path, editor_prefixes)

    if path.startswith(f"{STATIC_PREFIX}/"):
        denied = tailscale_denied(request)
        if denied is not None:
            return denied

    if path.startswith(f"{STATIC_PREFIX}/{FRAME_PREFIX}") and request.method in {"GET", "HEAD"}:
        session_id = request.app.state.editor_proxy.frame_session_id(path.removeprefix(f"{STATIC_PREFIX}/"))
        if not session_id or not auth.store.get_session(session_id):
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        request.state.editor_frame = True
        return None

    session = session_from_request(request, auth.config, auth.store)
    if session is None:
        if _wants_html(request) and request.method in {"GET", "HEAD"}:
            target = request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(
                f"/auth/login?next={quote(target, safe='')}",
                status_code=302,
            )
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    denied = tailscale_denied(request)
    if denied is not None:
        return denied

    if request.method not in {"GET", "HEAD", "OPTIONS"} and not _agent_path(path):
        if not csrf_valid(request, session):
            return JSONResponse({"detail": "Invalid CSRF token"}, status_code=403)
        origin = request.headers.get("origin", "").rstrip("/")
        if origin and origin != controller.base_url:
            return JSONResponse({"detail": "Invalid request origin"}, status_code=403)

    absent = _editor_absent(controller, path, editor_prefixes)
    if absent is not None:
        return absent
    request.state.auth_session = session
    return None
