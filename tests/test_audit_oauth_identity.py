import secrets
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.auth_session import SESSION_COOKIE
from localci.auth_store import AuthStore
from localci.oauth_identity import main
from localci.store import Store

CALLBACK = "/auth/github/callback"


@pytest.fixture
def oauth(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(32))
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42")
    monkeypatch.setenv("LOCALCI_URL", "https://example.com")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    calls = []
    profile = {"login": "original", "id": 42}

    async def post(self, url, *, headers, json):
        calls.append(json)
        return httpx.Response(200, json={"access_token": "fixture-only"}, request=httpx.Request("POST", url))

    async def get(self, url, *, headers):
        return httpx.Response(
            200, json=profile if url.endswith("/user") else [], request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    return tmp_path, calls, profile


def start(client):
    response = client.get("/auth/github?next=/runs")
    return parse_qs(urlsplit(response.headers["location"]).query)


def finish(client, params):
    return client.get(CALLBACK, params={"state": params["state"][0], "code": "fixture-code"})


def browser(app):
    return TestClient(app, base_url="https://example.com", follow_redirects=False)


def test_callback_origin(oauth, monkeypatch):
    monkeypatch.setenv("LOCALCI_URL", "https://example.com:8443/ci/")
    with browser(create_app(oauth[0], background=False)) as client:
        response = client.get("/auth/github", headers={"host": "untrusted.example.com"})
        query = parse_qs(urlsplit(response.headers["location"]).query)
        assert query["redirect_uri"] == ["https://example.com:8443/ci" + CALLBACK]
        cookie = response.headers["set-cookie"]
        for flag in ("Secure", "HttpOnly", "SameSite=lax", "Path=/ci" + CALLBACK, "Max-Age=600"):
            assert flag in cookie


def test_binding(oauth, monkeypatch):
    path, calls, _ = oauth
    app = create_app(path, background=False)
    with browser(app) as first:
        second = browser(app)
        one = start(first)
        two = start(second)
        assert SESSION_COOKIE not in finish(second, one).cookies
        assert SESSION_COOKIE not in finish(first, two).cookies
        assert not calls
        # RFC 7636 Appendix B gives an independent verifier/challenge pair.
        sample = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        with monkeypatch.context() as patch:
            patch.setattr("localci.auth_routes.secrets", SimpleNamespace(token_urlsafe=lambda size: sample))
            fresh = start(first)
        cookies = dict(first.cookies)
        response = finish(first, fresh)
        assert SESSION_COOKIE in response.cookies
        assert response.headers["location"] == "/runs"
        assert "Max-Age=0" in response.headers["set-cookie"]
        assert calls[0]["code_verifier"] == sample == cookies["myci_oauth_verifier"]
        assert fresh["code_challenge"] == ["E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"]
        assert fresh["code_challenge_method"] == ["S256"]
        first.cookies = cookies
        assert SESSION_COOKIE not in finish(first, fresh).cookies
        expired = start(second)
        app.state.controller.store.execute("UPDATE auth_oauth_states SET created=0")
        assert SESSION_COOKIE not in finish(second, expired).cookies
        assert len(calls) == 1


def test_rename_and_reuse(oauth):
    path, _, profile = oauth
    app = create_app(path, background=False)
    with browser(app) as client:
        assert SESSION_COOKIE in finish(client, start(client)).cookies
        profile["login"] = "renamed"
        assert SESSION_COOKIE in finish(client, start(client)).cookies
        profile.update(login="original", id=43)
        assert SESSION_COOKIE not in finish(client, start(client)).cookies
        rows = app.state.controller.store.rows("SELECT github_login FROM auth_users")
        assert [row["github_login"] for row in rows] == ["renamed"]


def test_populated_upgrade_and_relink(oauth, capsys):
    path, _, profile = oauth
    dbpath = path / "localci.db"
    with closing(sqlite3.connect(dbpath)) as db:
        db.executescript("""
        CREATE TABLE auth_login_attempts(key TEXT PRIMARY KEY,failures INTEGER,locked_until REAL);
        CREATE TABLE auth_pending_signups(email TEXT PRIMARY KEY,used INTEGER,expires_at REAL);
        CREATE TABLE auth_users(id TEXT PRIMARY KEY,email TEXT NOT NULL COLLATE NOCASE UNIQUE,
        password_hash TEXT NOT NULL DEFAULT '',github_login TEXT UNIQUE,provider TEXT NOT NULL,created REAL NOT NULL);
        INSERT INTO auth_users VALUES ('old','old@example.com','','original','github',1),
        ('other','other@example.com','','Original','github',1),('local','local@example.com','fixture-hash',NULL,'local',1);
        CREATE TABLE auth_sessions(id TEXT PRIMARY KEY,user_id TEXT,csrf_token TEXT,created REAL,expires_at REAL);
        INSERT INTO auth_sessions VALUES('expired','old','fixture',0,1),('keep','local','fixture',0,1);
        CREATE TABLE auth_oauth_states(state TEXT PRIMARY KEY,created REAL NOT NULL);
        INSERT INTO auth_oauth_states VALUES ('stale',1);
        PRAGMA user_version=13;
        """)
    main([str(dbpath), "list"])
    assert "old 'original'" in capsys.readouterr().out
    with closing(Store(dbpath)) as store:
        assert not store.rows("SELECT * FROM auth_oauth_states")
        assert [s["id"] for s in store.rows("SELECT id FROM auth_sessions")] == ["keep"]
    with (
        closing(sqlite3.connect(dbpath.with_suffix(".pre-v14.sqlite"))) as backup,
        closing(sqlite3.connect(path / "restore.db")) as restored,
    ):
        backup.backup(restored)
        assert restored.execute("PRAGMA user_version").fetchone() == (13,)
        assert restored.execute("SELECT COUNT(*) FROM auth_users").fetchone() == (3,)
    app = create_app(path, background=False)
    with browser(app) as client:
        profile["id"] = 43
        assert SESSION_COOKIE not in finish(client, start(client)).cookies
        profile["id"] = 42
        assert SESSION_COOKIE not in finish(client, start(client)).cookies
        auth = AuthStore(app.state.controller.store)
        main([str(dbpath), "relink", "old", "--verified-github-id", "42"])
        with pytest.raises(ValueError):
            auth.relink_github_user("other", 42)
        with pytest.raises(ValueError):
            auth.relink_github_user("old", 43)
        assert SESSION_COOKIE in finish(client, start(client)).cookies
        assert auth.store.rows("SELECT user_id FROM auth_sessions WHERE user_id='old'")


@pytest.mark.parametrize(
    "base",
    [
        "//example.com",
        "ftp://example.com",
        "https://user@example.com",
        "https://example.com/../ci",
        "https://example.com?next=/",
        "https://example.com/#fragment",
    ],
)
def test_invalid_base(oauth, monkeypatch, base):
    monkeypatch.setenv("LOCALCI_URL", base)
    with pytest.raises(RuntimeError, match="LOCALCI_URL"):
        create_app(oauth[0], background=False)


@pytest.mark.parametrize("entry", ["original", "id:0", "id:-1", "id:True", "org:"])
def test_allowlist_requires_stable_grant(oauth, monkeypatch, entry):
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", entry)
    with pytest.raises(RuntimeError, match="id:NUMBER"):
        create_app(oauth[0], background=False)


@pytest.mark.parametrize("invalid", [None, True, -1, 0, "42", 2**63])
def test_invalid_provider_id(oauth, invalid):
    path, _, profile = oauth
    profile["id"] = invalid
    with browser(create_app(path, background=False)) as client:
        response = finish(client, start(client))
        assert SESSION_COOKIE not in response.cookies
        assert "Max-Age=0" in response.headers["set-cookie"]


def test_stripped_proxy_prefix(oauth, monkeypatch):
    path, calls, _ = oauth
    monkeypatch.setenv("LOCALCI_URL", "https://example.com/ci")
    app = create_app(path, background=False)

    async def proxy(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, path=scope["path"].removeprefix("/ci"))
        await app(scope, receive, send)

    with browser(proxy) as client:
        start_response = client.get("/ci/auth/github")
        state = parse_qs(urlsplit(start_response.headers["location"]).query)["state"][0]
        response = client.get("/ci" + CALLBACK, params={"state": state, "code": "fixture-code"})
        assert SESSION_COOKIE in response.cookies
        assert calls[0]["redirect_uri"] == "https://example.com/ci" + CALLBACK
        assert "myci_oauth_verifier" not in client.cookies


def test_reused_login_with_independent_grant_is_a_new_account(oauth, monkeypatch):
    path, _, profile = oauth
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "id:42,id:43")
    app = create_app(path, background=False)
    with browser(app) as client:
        for github_id, name in [(42, "original"), (42, "renamed"), (43, "original")]:
            profile.update(id=github_id, login=name)
            assert SESSION_COOKIE in finish(client, start(client)).cookies
        rows = app.state.controller.store.rows(
            "SELECT id,provider_id,github_login FROM auth_users ORDER BY provider_id"
        )
        assert [(row["provider_id"], row["github_login"]) for row in rows] == [
            (42, "renamed"),
            (43, "original"),
        ]
        assert rows[0]["id"] != rows[1]["id"]


def test_cancel_consumes_only_matching_state(oauth):
    path, calls, _ = oauth
    app = create_app(path, background=False)
    with browser(app) as client:
        params = start(client)
        cookies = dict(client.cookies)
        response = client.get(CALLBACK, params={"state": params["state"][0], "error": "access_denied"})
        assert "Max-Age=0" in response.headers["set-cookie"]
        client.cookies = cookies
        assert SESSION_COOKIE not in finish(client, params).cookies
        assert not calls


def test_single_use_with_two_writers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with closing(Store(tmp_path / "localci.db")) as first, closing(Store(tmp_path / "localci.db")) as second:
        AuthStore(first).save_oauth_state("fixture-state", "fixture-challenge", "/runs")

        def consume(store):
            return AuthStore(store).consume_oauth_state("fixture-state", "fixture-challenge", 600)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(consume, [first, second]))
        assert outcomes.count("/runs") == outcomes.count(None) == 1
