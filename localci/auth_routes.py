"""Dashboard login pages and authentication API routes."""

from __future__ import annotations

import html
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from localci.auth_redirect import safe_redirect_path
from localci.auth_service import AuthService
from localci.auth_session import (
    apply_session_cookies,
    clear_session_cookies,
    new_oauth_state,
    session_from_request,
)
from localci.auth_signup import SIGNUP_GLOBAL_KEY, signup_allowed, signup_lock_key

INVALID_CREDENTIALS = "Invalid credentials"
SIGNUP_UNAVAILABLE = "Registration is not available for this email"
OAUTH_NEXT_COOKIE = "myci_oauth_next"


def _local_lock_key(email: str) -> str:
    return f"local:{email.strip().casefold()}"


def _login_html(
    service: AuthService,
    *,
    error: str = "",
    next_path: str = "/",
    signup: bool = False,
) -> str:
    config = service.config
    show_github = service.github.available(config)
    show_local = config.local_auth
    next_value = html.escape(next_path)
    error_block = f'<div id="notice">{html.escape(error)}</div>' if error else ""
    github_block = ""
    if show_github:
        github_block = (
            f'<form method="get" action="/auth/github">'
            f'<input type="hidden" name="next" value="{next_value}">'
            '<button type="submit" class="button primary" style="width:100%">Sign in with GitHub</button>'
            "</form>"
        )
    local_block = ""
    if show_local:
        local_block = f"""
        <form method="post" action="/auth/login" class="panel">
          <input type="hidden" name="next" value="{next_value}">
          <label>Email<input type="email" name="email" autocomplete="username" required></label>
          <label style="display:block;margin-top:14px">Password
            <input type="password" name="password" autocomplete="current-password" required></label>
          <div class="actions">
            <button type="submit" class="button primary">Sign in</button>
          </div>
        </form>"""
    signup_block = ""
    if config.local_auth and config.signup_enabled and not signup:
        signup_block = (
            '<p class="muted">Need an account? <a class="text-button" href="/auth/signup">Create one</a></p>'
        )
    title = "Create account" if signup else "Sign in"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} · my-ci</title>
  <link rel="stylesheet" href="/static/style.css">
  <link rel="stylesheet" href="/static/shell.css">
  <style>
    body {{display:grid;place-items:center;padding:24px}}
    main {{max-width:420px;width:100%;margin:0}}
    h1 {{font-size:28px;margin:6px 0 18px}}
    label {{display:block;margin-top:10px}}
    .panel {{margin-top:18px}}
  </style>
</head>
<body>
  <main>
    <div class="eyebrow">MY-CI</div>
    <h1>{title}</h1>
    <p class="muted">{"Register to open the dashboard." if signup else "Authenticate to open the dashboard."}</p>
    {error_block}
    {github_block if not signup else ""}
    {local_block if not signup else ""}
    {signup_block}
  </main>
</body>
</html>"""


def _signup_html(service: AuthService, *, error: str = "") -> str:
    error_block = f'<div id="notice">{html.escape(error)}</div>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Create account · my-ci</title>
  <link rel="stylesheet" href="/static/style.css">
  <link rel="stylesheet" href="/static/shell.css">
  <style>
    body {{display:grid;place-items:center;padding:24px}}
    main {{max-width:420px;width:100%;margin:0}}
    h1 {{font-size:28px;margin:6px 0 18px}}
    label {{display:block;margin-top:10px}}
    .panel {{margin-top:18px}}
  </style>
</head>
<body>
  <main>
    <div class="eyebrow">MY-CI</div>
    <h1>Create account</h1>
    {error_block}
    <form method="post" action="/auth/signup" class="panel">
      <label>Email<input type="email" name="email" autocomplete="username" required></label>
      <label style="display:block;margin-top:14px">Password
        <input type="password" name="password" autocomplete="new-password" minlength="8" required></label>
      <div class="actions">
        <button type="submit" class="button primary">Create account</button>
      </div>
    </form>
    <p class="muted"><a class="text-button" href="/auth/login">Back to sign in</a></p>
  </main>
</body>
</html>"""


def register_auth_routes(app, service: AuthService) -> None:
    router = APIRouter()
    github = service.github
    secure = service.config.secure_cookies

    def redirect_uri(request: Request) -> str:
        return str(request.base_url).rstrip("/") + "/auth/github/callback"

    @router.get("/auth/login", response_class=HTMLResponse)
    async def login_page(request: Request, error: str = "", next: str = "/"):
        if session_from_request(request, service.config, service.store):
            return RedirectResponse(safe_redirect_path(next), status_code=302)
        next_path = safe_redirect_path(next)
        return HTMLResponse(_login_html(service, error=error.replace("+", " "), next_path=next_path))

    @router.get("/auth/signup", response_class=HTMLResponse)
    async def signup_page(request: Request, error: str = ""):
        if not (service.config.local_auth and service.config.signup_enabled):
            raise HTTPException(404)
        if session_from_request(request, service.config, service.store):
            return RedirectResponse("/", status_code=302)
        return HTMLResponse(_signup_html(service, error=error.replace("+", " ")))

    @router.post("/auth/signup")
    async def signup(request: Request, email: str = Form(...), password: str = Form(...)):
        config = service.config
        if not (config.local_auth and config.signup_enabled):
            raise HTTPException(404)
        lock_key = signup_lock_key(email)
        if service.store.is_locked(
            lock_key,
            max_failures=config.max_login_failures,
            lockout_seconds=config.login_lockout_seconds,
        ):
            return RedirectResponse("/auth/signup?error=Too+many+attempts", status_code=303)
        if service.store.signup_global_capped(
            SIGNUP_GLOBAL_KEY,
            max_per_window=config.signup_max_per_window,
            window_seconds=config.signup_window_seconds,
        ):
            return RedirectResponse("/auth/signup?error=Too+many+attempts", status_code=303)
        if not signup_allowed(email, config.signup_allowlist):
            service.store.record_login_failure(lock_key)
            return RedirectResponse(
                "/auth/signup?error=" + quote(SIGNUP_UNAVAILABLE),
                status_code=303,
            )
        if len(password) < 8:
            service.store.record_login_failure(lock_key)
            return RedirectResponse("/auth/signup?error=Password+too+short", status_code=303)
        try:
            user = service.store.create_local_user(email, password)
        except ValueError:
            service.store.record_login_failure(lock_key)
            return RedirectResponse("/auth/signup?error=Email+already+registered", status_code=303)
        service.store.clear_login_failures(lock_key)
        service.store.record_signup_global(SIGNUP_GLOBAL_KEY, window_seconds=config.signup_window_seconds)
        session = service.store.create_session(user.id, ttl=config.session_max_age)
        response = RedirectResponse("/", status_code=303)
        apply_session_cookies(response, service.config, session)
        return response

    @router.get("/auth/github")
    async def github_start(request: Request, next: str = "/"):
        if not github.available(service.config):
            raise HTTPException(404)
        state = new_oauth_state()
        service.store.save_oauth_state(state)
        url = github.authorize_url_for(service.config, state, redirect_uri(request))
        response = RedirectResponse(url, status_code=302)
        next_safe = safe_redirect_path(next)
        response.set_cookie(
            OAUTH_NEXT_COOKIE,
            next_safe,
            httponly=True,
            samesite="lax",
            secure=secure,
            path="/auth",
        )
        return response

    @router.get("/auth/github/callback")
    async def github_callback(request: Request, code: str = "", state: str = ""):
        if not github.available(service.config):
            raise HTTPException(404)
        if not code or not state or not service.store.consume_oauth_state(state):
            return RedirectResponse("/auth/login?error=invalid+oauth+state", status_code=302)
        try:
            token = await github.exchange(service.config, code, redirect_uri(request))
            identity = await github.identity(token)
            if not await github.allowed(service.config, token, identity.login):
                return RedirectResponse("/auth/login?error=login+not+allowed", status_code=302)
            user = service.store.upsert_github_user(identity.login, identity.email)
        except ValueError:
            return RedirectResponse("/auth/login?error=login+account+conflict", status_code=302)
        except (httpx.HTTPError, RuntimeError):
            return RedirectResponse("/auth/login?error=GitHub+sign-in+failed", status_code=302)
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
        next_path = safe_redirect_path(request.cookies.get(OAUTH_NEXT_COOKIE))
        response = RedirectResponse(next_path, status_code=303)
        apply_session_cookies(response, service.config, session)
        response.delete_cookie(OAUTH_NEXT_COOKIE, path="/auth", secure=secure)
        return response

    @router.post("/auth/login")
    async def login_local(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Form("/"),
    ):
        if not service.config.local_auth:
            raise HTTPException(404)
        lock_key = _local_lock_key(email)
        if service.store.is_locked(
            lock_key,
            max_failures=service.config.max_login_failures,
            lockout_seconds=service.config.login_lockout_seconds,
        ):
            return RedirectResponse("/auth/login?error=Too+many+attempts", status_code=303)
        user = service.store.verify_local_password(email, password)
        if user is None:
            service.store.record_login_failure(lock_key)
            return RedirectResponse("/auth/login?error=" + quote(INVALID_CREDENTIALS), status_code=303)
        service.store.clear_login_failures(lock_key)
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
        target = safe_redirect_path(next)
        response = RedirectResponse(target, status_code=303)
        apply_session_cookies(response, service.config, session)
        return response

    @router.post("/auth/logout")
    async def logout(request: Request):
        session = session_from_request(request, service.config, service.store)
        response = RedirectResponse("/auth/login", status_code=303)
        if session:
            service.store.delete_session(session.id)
        clear_session_cookies(response, secure=secure)
        return response

    app.include_router(router)
