"""Signed session cookies and CSRF helpers."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import TYPE_CHECKING

from fastapi import Request, Response

if TYPE_CHECKING:
    from localci.auth_config import AuthConfig
    from localci.auth_store import AuthSession, AuthStore

SESSION_COOKIE = "myci_session"
CSRF_COOKIE = "myci_csrf"
SIGNUP_CSRF_COOKIE = "myci_signup_csrf"
CSRF_HEADER = "x-csrf-token"


def sign_session_cookie(secret: bytes, session_id: str) -> str:
    digest = hmac.new(secret, session_id.encode(), hashlib.sha256).hexdigest()
    return f"{session_id}.{digest}"


def _verify_sign(secret: bytes, value: str) -> str | None:
    if "." not in value:
        return None
    session_id, digest = value.rsplit(".", 1)
    expected = hmac.new(secret, session_id.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, digest):
        return None
    return session_id


def read_session_id(request: Request, config: AuthConfig) -> str | None:
    raw = request.cookies.get(SESSION_COOKIE, "")
    return verify_session_cookie(config.session_secret, raw) if raw else None


def verify_session_cookie(secret: bytes, value: str) -> str | None:
    return _verify_sign(secret, value)


def session_from_request(request: Request, config: AuthConfig, store: AuthStore) -> AuthSession | None:
    session_id = read_session_id(request, config)
    if not session_id:
        return None
    return store.get_session(session_id)


def apply_session_cookies(
    response: Response, config: AuthConfig, session: AuthSession, *, secure: bool | None = None
) -> None:
    secure = config.secure_cookies if secure is None else secure
    signed = sign_session_cookie(config.session_secret, session.id)
    response.set_cookie(
        SESSION_COOKIE,
        signed,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=config.session_max_age,
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        session.csrf_token,
        httponly=False,
        samesite="lax",
        secure=secure,
        max_age=config.session_max_age,
        path="/",
    )


def clear_session_cookies(response: Response, *, secure: bool = False) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", samesite="lax", secure=secure)
    response.delete_cookie(CSRF_COOKIE, path="/", samesite="lax", secure=secure)


def csrf_valid(request: Request, session: AuthSession) -> bool:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    supplied = request.headers.get(CSRF_HEADER, "")
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not supplied or not cookie:
        return False
    if not hmac.compare_digest(supplied, session.csrf_token):
        return False
    return hmac.compare_digest(cookie, session.csrf_token)


def new_oauth_state() -> str:
    return secrets.token_urlsafe(24)
