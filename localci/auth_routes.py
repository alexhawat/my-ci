"""Dashboard login pages and authentication API routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import logging
import secrets
import smtplib
from urllib.parse import quote, urlsplit

import anyio
import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from localci.auth_mailer import SignupMailMessage
from localci.auth_redirect import safe_redirect_path
from localci.auth_service import AuthService
from localci.auth_session import (
    SIGNUP_CSRF_COOKIE,
    apply_session_cookies,
    clear_session_cookies,
    new_oauth_state,
    session_from_request,
)
from localci.auth_signup import signup_allowed, signup_mailbox
from localci.auth_tokens import hash_signup_token

INVALID_CREDENTIALS = "Invalid credentials"
SIGNUP_ACK = "If this email can sign up, we sent a link."
SIGNUP_VERIFY_FAIL = "This confirmation link is invalid or has expired."
OAUTH_COOKIE = "myci_oauth_verifier"
OAUTH_TTL = 600
_logger = logging.getLogger(__name__)


def _local_lock_key(request: Request) -> str:
    # Only the ASGI server may resolve a trusted proxy. Never read forwarding headers here.
    host = request.client.host if request.client else "unknown"
    return "source:" + hashlib.sha256(host.encode()).hexdigest()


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


def _signup_html(service: AuthService, *, notice: str = "", error: str = "") -> str:
    message = notice or error
    notice_block = f'<div id="notice">{html.escape(message)}</div>' if message else ""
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
    {notice_block}
    <form method="post" action="/auth/signup" class="panel">
      <label>Email<input type="email" name="email" autocomplete="username" required></label>
      <div class="actions">
        <button type="submit" class="button primary">Email me a confirmation link</button>
      </div>
    </form>
    <p class="muted"><a class="text-button" href="/auth/login">Back to sign in</a></p>
  </main>
</body>
</html>"""


def _signup_verify_form_html(*, token: str, csrf_token: str, email: str) -> str:
    token_value = html.escape(token)
    csrf_value = html.escape(csrf_token)
    email_hint = html.escape(email)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Choose a password · my-ci</title>
  <link rel="stylesheet" href="/static/style.css">
  <link rel="stylesheet" href="/static/shell.css">
</head>
<body>
  <main>
    <h1>Choose a password</h1>
    <p class="muted">Confirming signup for {email_hint}.</p>
    <form method="post" action="/auth/signup/verify" class="panel">
      <input type="hidden" name="token" value="{token_value}">
      <input type="hidden" name="csrf_token" value="{csrf_value}">
      <label>Password<input type="password" name="password" autocomplete="new-password" minlength="8" required></label>
      <label style="display:block;margin-top:14px">Confirm password
        <input type="password" name="password_confirm" autocomplete="new-password" minlength="8" required></label>
      <div class="actions">
        <button type="submit" class="button primary">Create account</button>
      </div>
    </form>
  </main>
</body>
</html>"""


def _signup_verify_fail_html() -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Confirm signup · my-ci</title>
  <link rel="stylesheet" href="/static/style.css">
</head>
<body>
  <main>
    <h1>Confirm signup</h1>
    <p>{html.escape(SIGNUP_VERIFY_FAIL)}</p>
    <p class="muted"><a class="text-button" href="/auth/login">Back to sign in</a></p>
  </main>
</body>
</html>"""


def register_auth_routes(app, service: AuthService) -> None:
    router = APIRouter()
    # Real, dummy and signup hashes share a budget of two 64 MiB Argon2 jobs.
    password_slots = anyio.CapacityLimiter(2)
    github = service.github
    secure = service.config.secure_cookies

    redirect_uri = service.controller.base_url + "/auth/github/callback"
    callback = urlsplit(redirect_uri)
    oauth_secure = secure or callback.scheme == "https"

    def challenge(verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode()).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    @router.get("/auth/login", response_class=HTMLResponse)
    async def login_page(request: Request, error: str = "", next: str = "/"):
        if session_from_request(request, service.config, service.store):
            return RedirectResponse(safe_redirect_path(next), status_code=302)
        next_path = safe_redirect_path(next)
        return HTMLResponse(_login_html(service, error=error.replace("+", " "), next_path=next_path))

    def _signup_ack() -> RedirectResponse:
        return RedirectResponse("/auth/signup?notice=sent", status_code=303)

    @router.get("/auth/signup", response_class=HTMLResponse)
    async def signup_page(request: Request, notice: str = "", error: str = ""):
        if not (service.config.local_auth and service.config.signup_enabled):
            raise HTTPException(404)
        if session_from_request(request, service.config, service.store):
            return RedirectResponse("/", status_code=302)
        if notice == "sent":
            return HTMLResponse(_signup_html(service, notice=SIGNUP_ACK))
        return HTMLResponse(_signup_html(service, error=error.replace("+", " ")))

    def _send_signup(email: str) -> None:
        config = service.config
        mailer = service.mailer
        if mailer is None:
            return
        raw_token = service.store.reserve_signup(
            email, config, eligible=signup_allowed(email, config.signup_allowlist)
        )
        if raw_token is None:
            return
        sent = False
        try:
            verify_link = f"{config.public_base_url}/auth/signup/verify?token={quote(raw_token, safe='')}"
            mailer.send_verification(SignupMailMessage(to=email, link=verify_link))
            sent = True
        except (OSError, smtplib.SMTPException):
            _logger.warning("Signup verification email could not be sent")
        finally:
            service.store.finish_signup_delivery(email, raw_token, config, sent=sent)

    @router.post("/auth/signup")
    async def signup(request: Request):
        config = service.config
        if not (config.local_auth and config.signup_enabled):
            raise HTTPException(404)
        async with request.form() as form:
            values = form.getlist("email")
            if len(values) == 1 and isinstance(values[0], str):
                mailbox = signup_mailbox(values[0])
                if mailbox is not None:
                    await asyncio.to_thread(_send_signup, mailbox)
        return _signup_ack()

    @router.get("/auth/signup/verify", response_class=HTMLResponse)
    async def signup_verify_form(request: Request, token: str = ""):
        config = service.config
        if not (config.local_auth and config.signup_enabled):
            raise HTTPException(404)
        if not token:
            return HTMLResponse(_signup_verify_fail_html(), status_code=400)
        email = service.store.peek_pending_signup(hash_signup_token(token))
        if (
            email is None
            or not signup_allowed(email, config.signup_allowlist)
            or service.store.user_by_email(email) is not None
        ):
            return HTMLResponse(_signup_verify_fail_html(), status_code=400)
        csrf_token = secrets.token_urlsafe(24)
        body = _signup_verify_form_html(token=token, csrf_token=csrf_token, email=email)
        response = HTMLResponse(body)
        response.set_cookie(
            SIGNUP_CSRF_COOKIE,
            csrf_token,
            httponly=True,
            samesite="lax",
            secure=secure,
            max_age=min(config.signup_token_ttl_seconds, 3600),
            path="/auth/signup",
        )
        return response

    @router.post("/auth/signup/verify")
    async def signup_verify_complete(
        request: Request,
        token: str = Form(""),
        password: str = Form(""),
        password_confirm: str = Form(""),
        csrf_token: str = Form(""),
    ):
        config = service.config
        fail = HTMLResponse(_signup_verify_fail_html(), status_code=400)
        if not (config.local_auth and config.signup_enabled):
            raise HTTPException(404)
        cookie_csrf = request.cookies.get(SIGNUP_CSRF_COOKIE, "")
        if (
            not token
            or not csrf_token
            or not cookie_csrf
            or not hmac.compare_digest(csrf_token, cookie_csrf)
            or password != password_confirm
            or len(password) < 8
        ):
            return fail
        email = service.store.consume_pending_signup(hash_signup_token(token))
        if (
            email is None
            or not signup_allowed(email, config.signup_allowlist)
            or service.store.user_by_email(email) is not None
        ):
            return fail
        try:
            user = await anyio.to_thread.run_sync(
                service.store.create_local_user, email, password, limiter=password_slots
            )
        except ValueError:
            return fail
        session = service.store.create_session(user.id, ttl=config.session_max_age)
        response = RedirectResponse("/", status_code=303)
        apply_session_cookies(response, config, session)
        response.delete_cookie(SIGNUP_CSRF_COOKIE, path="/auth/signup", secure=secure)
        return response

    @router.get("/auth/github")
    async def github_start(request: Request, next: str = "/"):
        if not github.available(service.config):
            raise HTTPException(404)
        state = new_oauth_state()
        verifier = secrets.token_urlsafe(32)
        binding = challenge(verifier)
        service.store.save_oauth_state(state, binding, safe_redirect_path(next))
        url = github.authorize_url_for(service.config, state, redirect_uri, binding)
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(
            OAUTH_COOKIE,
            verifier,
            max_age=OAUTH_TTL,
            httponly=True,
            samesite="lax",
            secure=oauth_secure,
            path=callback.path,
        )
        return response

    @router.get("/auth/github/callback")
    async def github_callback(request: Request, code: str = "", state: str = ""):
        if not github.available(service.config):
            raise HTTPException(404)

        def redirect(path: str, status: int = 302) -> RedirectResponse:
            response = RedirectResponse(path, status_code=status)
            response.delete_cookie(
                OAUTH_COOKIE, path=callback.path, secure=oauth_secure, httponly=True, samesite="lax"
            )
            return response

        verifier = request.cookies.get(OAUTH_COOKIE, "")
        next_path = (
            service.store.consume_oauth_state(state, challenge(verifier), OAUTH_TTL)
            if verifier and state
            else None
        )
        if not code or next_path is None:
            return redirect("/auth/login?error=invalid+oauth+state")
        try:
            token = await github.exchange(service.config, code, redirect_uri, verifier)
            identity = await github.identity(token)
            if not await github.allowed(service.config, token, identity.github_id):
                return redirect("/auth/login?error=login+not+allowed")
            user = service.store.upsert_github_user(identity.github_id, identity.login, identity.email)
        except ValueError:
            return redirect("/auth/login?error=account+conflict+contact+operator+for+verified+GitHub+relink")
        except (httpx.HTTPError, RuntimeError):
            return redirect("/auth/login?error=GitHub+sign-in+failed")
        session = service.store.create_session(user.id, ttl=service.config.session_max_age)
        response = redirect(next_path, 303)
        apply_session_cookies(response, service.config, session)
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
        lock_key = _local_lock_key(request)
        expiry = await asyncio.to_thread(service.store.reserve_login, lock_key, service.config)
        if expiry is None:
            return RedirectResponse("/auth/login?error=Too+many+attempts", status_code=303)
        user = await anyio.to_thread.run_sync(
            service.store.verify_local_password, email, password, limiter=password_slots
        )
        if user is None:
            return RedirectResponse("/auth/login?error=" + quote(INVALID_CREDENTIALS), status_code=303)
        await asyncio.to_thread(service.store.refund_login, lock_key, expiry)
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
