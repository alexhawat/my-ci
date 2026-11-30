import os
import secrets
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.auth_config import AuthConfig
from localci.auth_providers import GitHubOAuthProvider
from localci.auth_session import SESSION_COOKIE, sign_session_cookie

TAILSCALE = "owner@example.com"


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "octocat,fixture-user")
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
        {"raise_for_status": lambda self: None, "json": lambda self: {"login": "octocat"}},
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
    controller.store.execute(
        "INSERT INTO auth_oauth_states(state,created) VALUES(?,?)", ("state-2", time.time())
    )
    provider = http.app.state.auth.github
    monkeypatch.setattr(provider, "exchange", AsyncMock(return_value="access"))
    monkeypatch.setattr(
        provider,
        "identity",
        AsyncMock(side_effect=httpx.HTTPStatusError("403", request=None, response=None)),
    )
    response = http.get("/auth/github/callback?code=good&state=state-2", follow_redirects=False)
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
    )
    assert not await provider.allowed(config, "token", "bob")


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
    controller.store.execute(
        "INSERT INTO auth_oauth_states(state,created) VALUES(?,?)", ("state-1", time.time())
    )
    from localci.auth_providers import OAuthIdentity

    provider = http.app.state.auth.github
    monkeypatch.setattr(provider, "exchange", AsyncMock(return_value="access"))
    monkeypatch.setattr(
        provider,
        "identity",
        AsyncMock(return_value=OAuthIdentity(login="octocat", email="octocat@users.noreply.github.com")),
    )
    monkeypatch.setattr(provider, "allowed", AsyncMock(return_value=True))
    response = http.get("/auth/github/callback?code=good&state=state-1", follow_redirects=False)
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


def test_login_lockout_keys_on_email(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "octocat")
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
    )
    provider._member_of = AsyncMock(return_value=True)
    assert await provider.allowed(config, "token", "someone")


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
        auth_store.upsert_github_user("octocat", "taken@example.com")


@pytest.fixture
def signup_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "newuser@example.com,@example.com,admin@example.com")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "octocat")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    with TestClient(app, base_url=app.state.controller.base_url) as http:
        yield http, app.state.controller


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


def test_signup_success_allowlisted(signup_env):
    http, _ = signup_env
    password = secrets.token_urlsafe(16)
    response = http.post(
        "/auth/signup",
        data={"email": "newuser@example.com", "password": password},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert SESSION_COOKIE in response.cookies


def test_signup_rejects_duplicate_email(signup_env):
    http, controller = signup_env
    password = secrets.token_urlsafe(16)
    http.post(
        "/auth/signup",
        data={"email": "newuser@example.com", "password": password},
        follow_redirects=False,
    )
    http.cookies.clear()
    dup = http.post(
        "/auth/signup",
        data={"email": "newuser@example.com", "password": secrets.token_urlsafe(16)},
        follow_redirects=False,
    )
    assert "already+registered" in dup.headers["location"]
    lock_rows = controller.store.rows(
        "SELECT key FROM auth_login_attempts WHERE key=?", ("local:admin@example.com",)
    )
    assert not lock_rows


def test_signup_rejects_short_password(signup_env):
    http, _ = signup_env
    response = http.post(
        "/auth/signup",
        data={"email": "other@example.com", "password": "short"},
        follow_redirects=False,
    )
    assert "too+short" in response.headers["location"].casefold()


def test_signup_disabled_returns_404(auth_env):
    http, _ = auth_env
    assert http.get("/auth/signup").status_code == 404
    assert (
        http.post(
            "/auth/signup",
            data={"email": "nobody@example.com", "password": "longenough1"},
        ).status_code
        == 404
    )


def test_signup_not_allowlisted_generic_error(signup_env):
    http, _ = signup_env
    response = http.post(
        "/auth/signup",
        data={"email": "stranger@example.org", "password": secrets.token_urlsafe(16)},
        follow_redirects=False,
    )
    assert "Registration" in response.headers["location"]


def test_signup_domain_suffix_allowlisted(signup_env):
    http, _ = signup_env
    response = http.post(
        "/auth/signup",
        data={"email": "anyone@example.com", "password": secrets.token_urlsafe(16)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_signup_global_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ENABLED", "1")
    monkeypatch.setenv("MYCI_SIGNUP_ALLOWLIST", "u1@example.com,u2@example.com,u3@example.com")
    monkeypatch.setenv("MYCI_SIGNUP_MAX_PER_WINDOW", "2")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "octocat")
    app = create_app(tmp_path, background=False)
    with TestClient(app) as http:
        for email in ("u1@example.com", "u2@example.com"):
            r = http.post(
                "/auth/signup",
                data={"email": email, "password": secrets.token_urlsafe(16)},
                follow_redirects=False,
            )
            assert r.status_code == 303
            http.cookies.clear()
        blocked = http.post(
            "/auth/signup",
            data={"email": "u3@example.com", "password": secrets.token_urlsafe(16)},
            follow_redirects=False,
        )
        assert "Too+many" in blocked.headers["location"]


def test_signup_failures_do_not_lock_admin_login(signup_env):
    http, controller = signup_env
    admin_password = secrets.token_urlsafe(16)
    login_session(http, controller, email="admin@example.com", password=admin_password)
    http.cookies.clear()
    for _ in range(6):
        http.post(
            "/auth/signup",
            data={"email": "admin@example.com", "password": "short"},
            follow_redirects=False,
        )
    still_in = http.post(
        "/auth/login",
        data={"email": "admin@example.com", "password": admin_password, "next": "/"},
        follow_redirects=False,
    )
    assert still_in.status_code == 303
    assert SESSION_COOKIE in still_in.cookies
