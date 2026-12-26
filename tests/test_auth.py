import os
import secrets
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.auth_config import AuthConfig
from localci.auth_mailer import CapturingSignupMailer, SignupMailer, SignupMailMessage
from localci.auth_maintenance import prune_auth_tables
from localci.auth_providers import GitHubOAuthProvider
from localci.auth_session import SESSION_COOKIE, SIGNUP_CSRF_COOKIE, sign_session_cookie
from localci.auth_signup import SIGNUP_GLOBAL_KEY
from localci.auth_tokens import hash_signup_token

TAILSCALE = "owner@example.com"
_SIGNUP_SMTP_ENV = {
    "MYCI_PUBLIC_BASE_URL": "https://dashboard.example.com",
    "MYCI_SMTP_HOST": "smtp.example.com",
    "MYCI_SMTP_FROM": "noreply@example.com",
}


def _auth_config_smtp_defaults():
    return {
        "signup_token_ttl_seconds": 1800,
        "public_base_url": "",
        "smtp_host": "",
        "smtp_port": 587,
        "smtp_username": "",
        "smtp_password": "",
        "smtp_from": "",
        "smtp_starttls": True,
    }


def _signup_ack(response):
    assert response.status_code == 303
    assert response.headers["location"].endswith("/auth/signup?notice=sent")
    assert SESSION_COOKIE not in response.cookies


def _token_from_verify_link(link: str) -> str:
    return parse_qs(urlparse(link).query)["token"][0]


class FailingSignupMailer(SignupMailer):
    def send_verification(self, message: SignupMailMessage) -> None:
        raise OSError("smtp unreachable")


def _signup_post(http, email, **extra):
    headers = extra.pop("headers", None)
    kwargs = {"data": {"email": email, **extra}, "follow_redirects": False}
    if headers:
        kwargs["headers"] = headers
    return http.post("/auth/signup", **kwargs)


def _finish_signup(http, token: str, password: str):
    page = http.get(f"/auth/signup/verify?token={token}", follow_redirects=False)
    assert page.status_code == 200
    csrf = http.cookies.get(SIGNUP_CSRF_COOKIE)
    return http.post(
        "/auth/signup/verify",
        data={
            "token": token,
            "password": password,
            "password_confirm": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    with TestClient(app, base_url=controller.base_url) as http:
        yield http, controller


def login_session(http, controller, email="admin@example.com", password=None, tailscale=None):
    password = password or secrets.token_urlsafe(16)
    controller.store.execute(
        "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
        ("u1", email, PasswordHasher().hash(password), None, "local", 1.0),
    )
    headers = {}
    ts = tailscale
    if ts is None:
        ts = os.environ.get("LOCALCI_TAILSCALE_LOGIN", "").strip() or None
    if ts:
        headers["Tailscale-User-Login"] = ts
    response = http.post(
        "/auth/login",
        data={"email": email, "password": password, "next": "/"},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert SESSION_COOKIE in response.cookies
    return http, password


def auth_headers(http, tailscale: str | None = None):
    headers = {"X-CSRF-Token": http.cookies.get("myci_csrf")}
    if tailscale:
        headers["Tailscale-User-Login"] = tailscale
    return headers


def test_auth_disabled_denies_dashboard_without_tailscale_login(tmp_path, monkeypatch):
    monkeypatch.delenv("MYCI_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    with TestClient(app) as http:
        assert http.get("/healthz").status_code == 200
        assert http.get("/api/state").status_code == 403
        assert http.get("/", headers={"Accept": "text/html"}).status_code == 403


def test_auth_disabled_leaves_tailscale_behavior(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", TAILSCALE)
    monkeypatch.delenv("MYCI_AUTH_ENABLED", raising=False)
    app = create_app(tmp_path, background=False)
    with TestClient(app) as http:
        assert http.get("/healthz").status_code == 200
        assert http.get("/api/state").status_code == 403
        assert http.get("/api/state", headers={"Tailscale-User-Login": TAILSCALE}).status_code == 200
        assert http.get("/static/app.js").status_code == 403


def test_auth_enabled_allows_static_without_session(auth_env):
    http, _ = auth_env
    assert http.get("/static/app.js").status_code == 200


def test_auth_enabled_protects_api(auth_env):
    http, _ = auth_env
    assert http.get("/healthz").status_code == 200
    assert http.get("/api/state").status_code == 401
    assert http.get("/auth/login").status_code == 200


def test_tailscale_protects_auth_and_static_when_configured(auth_env, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", TAILSCALE)
    http, _ = auth_env
    tail_headers = {"Tailscale-User-Login": TAILSCALE}
    assert http.get("/healthz").status_code == 200
    assert http.get("/auth/login").status_code == 403
    assert http.get("/auth/github?next=/").status_code == 403
    assert http.get("/static/app.js").status_code == 403
    assert http.get("/auth/login", headers=tail_headers).status_code == 200
    assert http.get("/static/app.js", headers=tail_headers).status_code == 200


def test_tailscale_and_session_both_required(auth_env, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", TAILSCALE)
    http, controller = auth_env
    login_session(http, controller, tailscale=TAILSCALE)
    assert http.get("/api/state", headers=auth_headers(http)).status_code == 403
    assert http.get("/api/state", headers=auth_headers(http, TAILSCALE)).status_code == 200
    body = http.get("/api/state", headers=auth_headers(http, TAILSCALE)).json()
    assert body["dashboard_auth"] == {"enabled": True, "session": True}


def test_tailscale_rejects_session_with_wrong_identity(auth_env, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", TAILSCALE)
    http, controller = auth_env
    login_session(http, controller, tailscale=TAILSCALE)
    assert http.get("/api/state", headers=auth_headers(http, "other@example.com")).status_code == 403


def test_login_success_and_failure_and_hash(auth_env):
    http, controller = auth_env
    login_session(http, controller)
    assert http.get("/api/state", headers=auth_headers(http)).status_code == 200
    rows = controller.store.rows("SELECT password_hash FROM auth_users WHERE email=?", ("admin@example.com",))
    assert rows[0]["password_hash"].startswith("$argon2")
    http.cookies.clear()
    bad = http.post(
        "/auth/login",
        data={"email": "admin@example.com", "password": "wrong", "next": "/"},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "Invalid" in bad.headers["location"]


def test_logout_clears_session(auth_env):
    http, controller = auth_env
    login_session(http, controller)
    headers = auth_headers(http)
    assert http.get("/api/state", headers=headers).status_code == 200
    assert http.post("/auth/logout", headers=headers, follow_redirects=False).status_code == 303
    assert http.get("/api/state", headers=headers).status_code == 401


def test_github_callback_rejects_bad_state(auth_env, monkeypatch):
    http, _ = auth_env
    monkeypatch.setattr(
        "localci.auth_providers.GitHubOAuthProvider.exchange",
        AsyncMock(side_effect=AssertionError("no exchange")),
    )
    response = http.get("/auth/github/callback?code=abc&state=missing", follow_redirects=False)
    assert response.status_code == 302
    assert "invalid+oauth+state" in response.headers["location"]


@pytest.mark.asyncio
async def test_github_identity_requires_verified_email(monkeypatch):
    provider = GitHubOAuthProvider()
    user_response = type(
        "R",
        (),
        {"raise_for_status": lambda self: None, "json": lambda self: {"id": 42, "login": "octocat"}},
    )()
    emails_response = type(
        "R",
        (),
        {
            "raise_for_status": lambda self: None,
            "json": lambda self: [
                {"email": "unverified@example.com", "primary": True, "verified": False},
                {"email": "good@example.com", "primary": False, "verified": True},
            ],
        },
    )()

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            if url.endswith("/user"):
                return user_response
            return emails_response

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: FakeClient())
    identity = await provider.identity("token")
    assert identity.login == "octocat"
    assert identity.email == "good@example.com"


@pytest.mark.asyncio
async def test_github_identity_http_error_maps_to_sign_in_failure(auth_env, monkeypatch):
    http, controller = auth_env
    start = http.get("/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    provider = http.app.state.auth.github
    monkeypatch.setattr(provider, "exchange", AsyncMock(return_value="access"))
    monkeypatch.setattr(
        provider,
        "identity",
        AsyncMock(side_effect=httpx.HTTPStatusError("403", request=None, response=None)),
    )
    response = http.get(f"/auth/github/callback?code=good&state={state}", follow_redirects=False)
    assert response.status_code == 302
    assert "GitHub+sign-in+failed" in response.headers["location"]


@pytest.mark.asyncio
async def test_github_allowlist_blocks_login():
    provider = GitHubOAuthProvider()
    config = AuthConfig(
        enabled=True,
        session_secret=b"x",
        secure_cookies=False,
        session_max_age=3600,
        github_client_id="id",
        github_client_secret="secret",
        github_allowlist=("alice",),
        local_auth=False,
        signup_enabled=False,
        signup_allowlist=(),
        signup_max_per_window=5,
        signup_window_seconds=3600,
        admin_email="",
        admin_password="",
        max_login_failures=5,
        login_lockout_seconds=60,
        **_auth_config_smtp_defaults(),
    )
    assert not await provider.allowed(config, "token", 42)


def test_agent_bearer_without_dashboard_session(auth_env):
    http, controller = auth_env
    from localci.agent_tokens import token_store_from_controller

    token_store = token_store_from_controller(controller)
    controller.store.save_integrations({"agent_access": True})
    raw, _ = token_store.create("automation", ["read"])
    response = http.get("/api/agent/v1/repos", headers={"Authorization": f"Bearer {raw}"})
    assert response.status_code == 200


def test_github_allowlist_required_when_oauth_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.delenv("MYCI_GITHUB_ALLOWLIST", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_GITHUB_ALLOWLIST"):
        create_app(tmp_path, background=False)


def test_session_secret_required(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.delenv("MYCI_SESSION_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_SESSION_SECRET"):
        create_app(tmp_path, background=False)


def test_seed_admin_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_ADMIN_EMAIL", "seed@example.com")
    monkeypatch.setenv("MYCI_ADMIN_PASSWORD", secrets.token_urlsafe(16))
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    with TestClient(app):
        rows = controller.store.rows("SELECT email FROM auth_users WHERE email=?", ("seed@example.com",))
        assert rows


def test_github_oauth_flow_mocked(auth_env, monkeypatch):
    http, controller = auth_env
    start = http.get("/auth/github", follow_redirects=False)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    from localci.auth_providers import OAuthIdentity

    provider = http.app.state.auth.github
    monkeypatch.setattr(provider, "exchange", AsyncMock(return_value="access"))
    monkeypatch.setattr(
        provider,
        "identity",
        AsyncMock(
            return_value=OAuthIdentity(
                github_id=42, login="octocat", email="octocat@users.noreply.github.com"
            )
        ),
    )
    monkeypatch.setattr(provider, "allowed", AsyncMock(return_value=True))
    response = http.get(f"/auth/github/callback?code=good&state={state}", follow_redirects=False)
    assert response.status_code in {302, 303}
    assert SESSION_COOKIE in response.cookies
    assert http.get("/api/state", headers=auth_headers(http)).status_code == 200


def test_signed_session_tamper(auth_env):
    http, controller = auth_env
    login_session(http, controller)
    session_id = controller.store.rows("SELECT id FROM auth_sessions")[0]["id"]
    bad = sign_session_cookie(secrets.token_bytes(16), session_id)
    http.cookies.clear()
    http.cookies[SESSION_COOKIE] = bad
    assert http.get("/api/state").status_code == 401


def test_html_redirect_to_login(auth_env):
    http, _ = auth_env
    response = http.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/auth/login")
    assert "next=%2F" in response.headers["location"]


def test_login_rejects_open_redirect(auth_env):
    http, controller = auth_env
    password = secrets.token_urlsafe(16)
    controller.store.execute(
        "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
        ("u2", "other@example.com", PasswordHasher().hash(password), None, "local", 1.0),
    )
    response = http.post(
        "/auth/login",
        data={"email": "other@example.com", "password": password, "next": "//evil.example"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_login_lockout_ignores_forwarding_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42")
    monkeypatch.setenv("MYCI_LOGIN_MAX_FAILURES", "2")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    with TestClient(app, base_url=app.state.controller.base_url) as http:
        controller = app.state.controller
        login_session(http, controller, email="lock@example.com")
        http.cookies.clear()
        for _ in range(2):
            http.post(
                "/auth/login",
                data={"email": "lock@example.com", "password": "wrong", "next": "/"},
                follow_redirects=False,
            )
        blocked = http.post(
            "/auth/login",
            data={"email": "lock@example.com", "password": "wrong", "next": "/"},
            headers={"X-Forwarded-For": "203.0.113.9"},
            follow_redirects=False,
        )
        assert "Too+many" in blocked.headers["location"]


def test_github_oauth_scope_includes_org_read():
    provider = GitHubOAuthProvider()
    config = AuthConfig(
        enabled=True,
        session_secret=b"x",
        secure_cookies=False,
        session_max_age=3600,
        github_client_id="id",
        github_client_secret="secret",
        github_allowlist=("org:acme",),
        local_auth=False,
        signup_enabled=False,
        signup_allowlist=(),
        signup_max_per_window=5,
        signup_window_seconds=3600,
        admin_email="",
        admin_password="",
        max_login_failures=5,
        login_lockout_seconds=60,
        **_auth_config_smtp_defaults(),
    )
    assert "read:org" in provider.oauth_scope(config)


@pytest.mark.asyncio
async def test_github_org_allowlist_checks_membership():
    provider = GitHubOAuthProvider()
    config = AuthConfig(
        enabled=True,
        session_secret=b"x",
        secure_cookies=False,
        session_max_age=3600,
        github_client_id="id",
        github_client_secret="secret",
        github_allowlist=("org:acme",),
        local_auth=False,
        signup_enabled=False,
        signup_allowlist=(),
        signup_max_per_window=5,
        signup_window_seconds=3600,
        admin_email="",
        admin_password="",
        max_login_failures=5,
        login_lockout_seconds=60,
        **_auth_config_smtp_defaults(),
    )
    provider._member_of = AsyncMock(return_value=True)
    assert await provider.allowed(config, "token", 42)


def test_github_upsert_email_conflict(auth_env):
    http, controller = auth_env
    controller.store.execute(
        "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
        ("u3", "taken@example.com", PasswordHasher().hash("x"), None, "local", 1.0),
    )
    store = controller.store
    from localci.auth_store import AuthStore

    auth_store = AuthStore(store)
    with pytest.raises(ValueError, match="conflicts"):
        auth_store.upsert_github_user(42, "octocat", "taken@example.com")


@pytest.fixture
def signup_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "newuser@example.com,@example.com,admin@example.com")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42")
    for key, value in _SIGNUP_SMTP_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    mailer = CapturingSignupMailer()
    app.state.auth.mailer = mailer
    with TestClient(app, base_url=app.state.controller.base_url) as http:
        yield http, app.state.controller, mailer


def test_signup_allowlist_required_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.delenv("MYCI_SIGNUP_ALLOWLIST", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_SIGNUP_ALLOWLIST"):
        create_app(tmp_path, background=False)


def test_signup_requires_local_auth_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "a@example.com")
    monkeypatch.delenv("MYCI_LOCAL_AUTH_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_LOCAL_AUTH_ENABLED"):
        create_app(tmp_path, background=False)


def test_signup_smtp_and_public_base_required(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "a@example.com")
    monkeypatch.delenv("MYCI_PUBLIC_BASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_PUBLIC_BASE_URL"):
        create_app(tmp_path, background=False)
    monkeypatch.setenv("MYCI_PUBLIC_BASE_URL", "https://dashboard.example.com")
    monkeypatch.delenv("MYCI_SMTP_HOST", raising=False)
    with pytest.raises(RuntimeError, match="MYCI_SMTP"):
        create_app(tmp_path, background=False)


def test_signup_success_allowlisted(signup_env):
    http, controller, mailer = signup_env
    password = secrets.token_urlsafe(16)
    _signup_ack(_signup_post(http, "newuser@example.com"))
    assert len(mailer.sent) == 1
    assert not controller.store.rows("SELECT id FROM auth_users WHERE email=?", ("newuser@example.com",))
    token = _token_from_verify_link(mailer.sent[0].link)
    verify = _finish_signup(http, token, password)
    assert verify.status_code == 303
    assert SESSION_COOKIE in verify.cookies


def test_signup_post_ignores_password_field(signup_env):
    http, _, mailer = signup_env
    _signup_ack(
        _signup_post(
            http,
            "newuser@example.com",
            password="attacker-chosen-ignored",
        )
    )
    assert len(mailer.sent) == 1


def test_signup_get_verify_does_not_consume(signup_env):
    http, _, mailer = signup_env
    _signup_post(http, "newuser@example.com")
    token = _token_from_verify_link(mailer.sent[0].link)
    first = http.get(f"/auth/signup/verify?token={token}", follow_redirects=False)
    second = http.get(f"/auth/signup/verify?token={token}", follow_redirects=False)
    assert first.status_code == 200
    assert second.status_code == 200


def test_signup_csrf_required_on_post_verify(signup_env):
    http, _, mailer = signup_env
    password = secrets.token_urlsafe(16)
    _signup_post(http, "newuser@example.com")
    token = _token_from_verify_link(mailer.sent[0].link)
    http.get(f"/auth/signup/verify?token={token}", follow_redirects=False)
    bad = http.post(
        "/auth/signup/verify",
        data={
            "token": token,
            "password": password,
            "password_confirm": password,
            "csrf_token": "wrong",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 400
    assert not http.cookies.get(SESSION_COOKIE)


def test_signup_attacker_cannot_pre_set_victim_password(signup_env):
    http, controller, mailer = signup_env
    victim = "newuser@example.com"
    attacker_guess = secrets.token_urlsafe(16)
    victim_password = secrets.token_urlsafe(16)
    _signup_post(http, victim, password=attacker_guess)
    token = _token_from_verify_link(mailer.sent[0].link)
    _finish_signup(http, token, victim_password)
    from localci.auth_store import AuthStore

    assert AuthStore(controller.store).verify_local_password(victim, attacker_guess) is None
    login = http.post(
        "/auth/login",
        data={"email": victim, "password": victim_password, "next": "/"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    assert SESSION_COOKIE in login.cookies


def test_signup_mailer_failure_still_acks_without_charging_cap(signup_env):
    http, controller, _ = signup_env
    http.app.state.auth.mailer = FailingSignupMailer()
    ack = _signup_post(http, "newuser@example.com")
    _signup_ack(ack)
    ineligible = _signup_post(http, "stranger@example.org")
    _signup_ack(ineligible)
    assert not controller.store.rows("SELECT key FROM auth_login_attempts WHERE key=?", (SIGNUP_GLOBAL_KEY,))
    assert not controller.store.rows("SELECT email FROM auth_pending_signups")


def test_signup_same_response_for_all_emails(signup_env):
    http, controller, mailer = signup_env
    controller.store.execute(
        "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
        ("existing", "exists@example.com", PasswordHasher().hash("x"), None, "local", 1.0),
    )
    samples = [
        _signup_post(http, "newuser@example.com"),
        _signup_post(http, "stranger@example.org"),
        _signup_post(http, "exists@example.com"),
    ]
    for response in samples:
        _signup_ack(response)
    assert len(mailer.sent) == 1


def test_signup_replaces_pending_on_resend(signup_env):
    http, controller, mailer = signup_env
    for _ in range(2):
        _signup_post(http, "newuser@example.com")
    assert len(mailer.sent) == 2
    assert controller.store.rows(
        "SELECT email FROM auth_pending_signups WHERE email=?", ("newuser@example.com",)
    )


def test_signup_token_stored_hashed(signup_env):
    http, controller, mailer = signup_env
    _signup_post(http, "newuser@example.com")
    raw = _token_from_verify_link(mailer.sent[0].link)
    row = controller.store.rows(
        "SELECT token_hash FROM auth_pending_signups WHERE email=?",
        ("newuser@example.com",),
    )[0]
    assert row["token_hash"] == hash_signup_token(raw)
    assert raw not in row["token_hash"]


def test_signup_verify_rejects_invalid_expired_reused(signup_env):
    http, controller, mailer = signup_env
    password = secrets.token_urlsafe(16)
    _signup_post(http, "anyone@example.com")
    token = _token_from_verify_link(mailer.sent[0].link)
    assert http.get("/auth/signup/verify?token=not-a-real-token", follow_redirects=False).status_code == 400
    assert http.get(f"/auth/signup/verify?token={token}", follow_redirects=False).status_code == 200
    done = _finish_signup(http, token, password)
    assert done.status_code == 303
    assert http.get(f"/auth/signup/verify?token={token}", follow_redirects=False).status_code == 400
    assert (
        http.post(
            "/auth/signup/verify",
            data={"token": token, "password": password, "password_confirm": password, "csrf_token": "x"},
            follow_redirects=False,
        ).status_code
        == 400
    )
    _signup_post(http, "newuser@example.com")
    expired_token = _token_from_verify_link(mailer.sent[-1].link)
    controller.store.execute(
        "UPDATE auth_pending_signups SET expires_at=? WHERE email=?",
        (time.time() - 10, "newuser@example.com"),
    )
    assert http.get(f"/auth/signup/verify?token={expired_token}", follow_redirects=False).status_code == 400


def test_signup_verify_refuses_if_user_registered_first(signup_env):
    http, controller, mailer = signup_env
    password = secrets.token_urlsafe(16)
    _signup_post(http, "newuser@example.com")
    token = _token_from_verify_link(mailer.sent[0].link)
    controller.store.execute(
        "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
        ("other", "newuser@example.com", PasswordHasher().hash(password), None, "local", 1.0),
    )
    assert http.get(f"/auth/signup/verify?token={token}", follow_redirects=False).status_code == 400


def test_signup_link_uses_public_base_not_host(signup_env):
    http, _, mailer = signup_env
    _signup_post(http, "newuser@example.com", headers={"Host": "evil.example.com"})
    assert mailer.sent[0].link.startswith("https://dashboard.example.com/auth/signup/verify")


def test_signup_disabled_returns_404(auth_env):
    http, _ = auth_env
    assert http.get("/auth/signup").status_code == 404
    assert http.post("/auth/signup", data={"email": "nobody@example.com"}).status_code == 404


def test_signup_global_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "u1@example.com,u2@example.com,u3@example.com")
    monkeypatch.setenv("MYCI_SIGNUP_MAX_PER_WINDOW", "2")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42")
    for key, value in _SIGNUP_SMTP_ENV.items():
        monkeypatch.setenv(key, value)
    app = create_app(tmp_path, background=False)
    app.state.auth.mailer = CapturingSignupMailer()
    with TestClient(app) as http:
        for email in ("u1@example.com", "u2@example.com"):
            _signup_ack(_signup_post(http, email))
        _signup_ack(_signup_post(http, "u3@example.com"))


def test_signup_failures_do_not_lock_admin_login(signup_env):
    http, controller, mailer = signup_env
    admin_password = secrets.token_urlsafe(16)
    login_session(http, controller, email="admin@example.com", password=admin_password)
    http.cookies.clear()
    for _ in range(6):
        _signup_post(http, "admin@example.com")
    still_in = http.post(
        "/auth/login",
        data={"email": "admin@example.com", "password": admin_password, "next": "/"},
        follow_redirects=False,
    )
    assert still_in.status_code == 303
    assert SESSION_COOKIE in still_in.cookies
    assert not mailer.sent


def test_ineligible_signup_writes_only_address_counter(signup_env):
    http, controller, _ = signup_env
    _signup_post(http, "stranger@example.org")
    keys = [row["key"] for row in controller.store.rows("SELECT key FROM auth_login_attempts")]
    assert keys == []
    assert controller.store.rows("SELECT attempts FROM auth_signup_attempts") == [{"attempts": 1}]


def test_signup_flood_does_not_clear_admin_login_lock(signup_env, monkeypatch):
    monkeypatch.setattr("localci.auth_maintenance.LOGIN_ATTEMPTS_ROW_CAP", 8)
    http, controller, _ = signup_env
    admin_password = secrets.token_urlsafe(16)
    login_session(http, controller, email="admin@example.com", password=admin_password)
    http.cookies.clear()
    for _ in range(5):
        http.post(
            "/auth/login",
            data={"email": "admin@example.com", "password": "wrong", "next": "/"},
            follow_redirects=False,
        )
    locked = http.post(
        "/auth/login",
        data={"email": "admin@example.com", "password": "wrong", "next": "/"},
        follow_redirects=False,
    )
    assert "Too+many" in locked.headers["location"]
    for index in range(40):
        _signup_post(http, f"noise{index}@example.org")
    assert controller.store.rows(
        "SELECT key FROM auth_login_attempts WHERE key LIKE 'source:%' AND failures=5"
    )
    still = http.post(
        "/auth/login",
        data={"email": "admin@example.com", "password": "wrong", "next": "/"},
        follow_redirects=False,
    )
    assert "Too+many" in still.headers["location"]


def test_eviction_keeps_signup_global_and_locked_login_rows(signup_env, monkeypatch):
    monkeypatch.setattr("localci.auth_maintenance.LOGIN_ATTEMPTS_ROW_CAP", 3)
    controller = signup_env[1]
    store = controller.store
    now = time.time()
    store.execute(
        "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
        (SIGNUP_GLOBAL_KEY, 2, now + 3600),
    )
    store.execute(
        "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
        ("local:admin@example.com", 5, now + 900),
    )
    for index in range(6):
        store.execute(
            "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
            (f"stale:signup:{index}", 1, None),
        )
    prune_auth_tables(store)
    keys = {row["key"] for row in store.rows("SELECT key FROM auth_login_attempts")}
    stale = [key for key in keys if key.startswith("stale:signup:")]
    assert SIGNUP_GLOBAL_KEY in keys
    assert "local:admin@example.com" in keys
    assert len(keys) == 3
    assert len(stale) == 1


def test_auth_tables_pruned(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    app = create_app(tmp_path, background=False)
    store = app.state.controller.store
    now = time.time()
    store.execute(
        "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
        ("old", 1, now - 60),
    )
    store.execute(
        "INSERT INTO auth_oauth_states(state,created,challenge,next_path) VALUES(?,?,'fixture','/')",
        ("stale", now - 7200),
    )
    store.execute(
        "INSERT INTO auth_pending_signups(email,token_hash,created,expires_at,used) VALUES(?,?,?,?,1)",
        ("gone@example.com", "a" * 64, now, now + 60),
    )
    prune_auth_tables(store)
    assert not store.rows("SELECT key FROM auth_login_attempts WHERE key=?", ("old",))
    assert not store.rows("SELECT state FROM auth_oauth_states WHERE state=?", ("stale",))
    assert not store.rows("SELECT email FROM auth_pending_signups WHERE email=?", ("gone@example.com",))
