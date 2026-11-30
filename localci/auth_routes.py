"""Dashboard login pages and authentication API routes."""

from __future__ import annotations

import html
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from localci.auth_service import AuthService
from localci.auth_session import (
    apply_session_cookies,
    clear_session_cookies,
    new_oauth_state,
    session_from_request,
)

INVALID_CREDENTIALS = "Invalid credentials"


class SignupInput(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"[^@]+@[^@]+\.[^@]+")
    password: str = Field(min_length=8, max_length=200)


def _login_html(service: AuthService, *, error: str = "", signup: bool = False) -> str:
    config = service.config
    show_github = service.github.available(config)
    show_local = config.local_auth
    error_block = f'<div id="notice">{html.escape(error)}</div>' if error else ""
    github_block = ""
    if show_github:
        github_block = (
            '<form method="get" action="/auth/github">'
            '<button type="submit" class="button primary" style="width:100%">Sign in with GitHub</button>'
            "</form>"
        )
    local_block = ""
    if show_local:
        local_block = """
        <form method="post" action="/auth/login" class="panel">
          <input type="hidden" name="next" value="/">
          <label>Email<input type="email" name="email" autocomplete="username" required></label>
          <label style="display:block;margin-top:14px">Password
            <input type="password" name="password" autocomplete="current-password" required></label>
          <div class="actions">
            <button type="submit" class="button primary">Sign in</button>
          </div>
        </form>"""
    signup_block = ""
    if config.signup_enabled:
        signup_block = (
            '<p class="muted">Need an account? <a class="text-button" href="/auth/signup">Create one</a></p>'
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in · my-ci</title>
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
    <h1>Sign in</h1>
    <p class="muted">Authenticate to open the dashboard.</p>
    {error_block}
    {github_block}
    {local_block}
    {signup_block if not signup else ""}
  </main>
</body>
</html>"""


def register_auth_routes(app, service: AuthService) -> None:
    router = APIRouter()
    github = service.github

    def redirect_uri(request: Request) -> str:
        return str(request.base_url).rstrip("/") + "/auth/github/callback"

    @router.get("/auth/login", response_class=HTMLResponse)
    async def login_page(request: Request, error: str = ""):
        if session_from_request(request, service.config, service.store):
            return RedirectResponse("/", status_code=302)
        return HTMLResponse(_login_html(service, error=error.replace("+", " ")))

    @router.get("/auth/signup", response_class=HTMLResponse)
    async def signup_page(request: Request):
        if not service.config.signup_enabled:
            raise HTTPException(404)
        if session_from_request(request, service.config, service.store):
            return RedirectResponse("/", status_code=302)
        return HTMLResponse(_login_html(service, signup=True) + "<!-- signup -->")

    @router.post("/auth/signup")
    async def signup(request: Request, body: SignupInput):
        if not service.config.signup_enabled:
            raise HTTPException(404)
        try:
            user = service.store.create_local_user(str(body.email), body.password)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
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
        response.set_cookie("myci_oauth_next", next, httponly=True, samesite="lax", path="/auth")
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
        except (httpx.HTTPError, RuntimeError):
            return RedirectResponse("/auth/login?error=GitHub+sign-in+failed", status_code=302)
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
        next_path = request.cookies.get("myci_oauth_next", "/") or "/"
        response = RedirectResponse(next_path, status_code=303)
        apply_session_cookies(response, service.config, session)
        response.delete_cookie("myci_oauth_next", path="/auth")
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
        client_key = f"local:{service.client_ip(request)}:{email.casefold()}"
        if service.store.is_locked(
            client_key,
            max_failures=service.config.max_login_failures,
            lockout_seconds=service.config.login_lockout_seconds,
        ):
            return RedirectResponse("/auth/login?error=Too+many+attempts", status_code=303)
        user = service.store.verify_local_password(email, password)
        if user is None:
            service.store.record_login_failure(client_key)
            return RedirectResponse("/auth/login?error=" + quote(INVALID_CREDENTIALS), status_code=303)
        service.store.clear_login_failures(client_key)
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        apply_session_cookies(response, service.config, session)
        return response

    @router.post("/auth/logout")
    async def logout(request: Request):
        session = session_from_request(request, service.config, service.store)
        response = RedirectResponse("/auth/login", status_code=303)
        if session:
            service.store.delete_session(session.id)
        clear_session_cookies(response, secure=service.config.secure_cookies)
        return response

    app.include_router(router)
