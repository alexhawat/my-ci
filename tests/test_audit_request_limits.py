"""Exercise the shipped request boundary with synthetic, chunked ASGI traffic."""

import asyncio
import json
import threading
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from starlette.requests import Request
from test_agent_access import _MCP_INIT, mcp_headers
from test_auth import signup_env as signup_env

from localci import web
from localci.agent_tokens import token_store_from_controller
from localci.auth_session import SESSION_COOKIE

FORM = 16 * 1024
AGENT = 1024 * 1024
ACCOUNT = "owner@example.com"
PASSWORD = "fixture-only-password"


def client(app, source="192.0.2.1"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(source, 1234)),
        base_url=app.state.controller.base_url,
    )


@pytest.mark.parametrize("length", [None, "1"])
@pytest.mark.parametrize(
    "method,path,limit,expected",
    [
        ("POST", "/auth/login", FORM, 303),
        ("POST", "/auth/signup", FORM, 303),
        ("POST", "/auth/signup/verify", FORM, 400),
        ("PATCH", "/api/agent/v1/repos/o/r", AGENT, 422),
        ("POST", "/api/agent/v1/editor/repos/o/r/effective", AGENT, 422),
        ("PUT", "/api/agent/v1/editor/repos/o/r/review", AGENT, 422),
        ("POST", "/agent/mcp/", AGENT, 200),
    ],
)
async def test_stream_before_parsing(signup_env, monkeypatch, method, path, limit, expected, length):
    http, controller, _ = signup_env
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    headers = {}
    if limit == AGENT:
        raw, _ = token_store_from_controller(controller).create("fixture", ["read", "write-config"])
        headers.update({"authorization": f"Bearer {raw}", "content-type": "application/json"})
        # Invalid JSON at the boundary reaches FastAPI's validation layer.
        prefix = b"{"
        if path == "/agent/mcp/":
            headers = mcp_headers(controller, raw)
            prefix = json.dumps(_MCP_INIT).encode()
    else:
        headers["content-type"] = "application/x-www-form-urlencoded"
        prefix = b"email=owner%40example.com&password=fixture-only-wrong&padding="
    if length:
        headers["content-length"] = length

    async def chunks(extra):
        yield prefix
        yield b" " * (limit - len(prefix))
        if extra:
            yield b"x"
            pytest.fail("read past overflow")

    async with client(http.app) as session:
        response = await session.request(method, path, headers=headers, content=chunks(False))
        assert response.status_code == expected
        parser = Mock(side_effect=AssertionError("parser called on overflow"))
        monkeypatch.setattr(Request, "json", parser)
        monkeypatch.setattr(Request, "form", parser)
        response = await session.request(method, path, headers=headers, content=chunks(True))
        assert response.status_code == 413
        parser.assert_not_called()


async def login(session, email=ACCOUNT, password="fixture-only-wrong"):
    return await session.post(
        "/auth/login",
        headers={"X-Forwarded-For": "203.0.113.1" if email == ACCOUNT else "203.0.113.2"},
        data={"email": email, "password": password},
    )


async def test_source_budget_and_expiry(signup_env, monkeypatch):
    http, _, _ = signup_env
    service = http.app.state.auth
    store = service.store
    store.create_local_user(ACCOUNT, PASSWORD)
    verify = Mock(wraps=store.verify_local_password)
    monkeypatch.setattr(store, "verify_local_password", verify)
    clock = Mock()
    clock.time.return_value = 2_000_000_000
    monkeypatch.setattr("localci.auth_store.time", clock)
    async with client(http.app) as first, client(http.app, "192.0.2.2") as second:
        failure = await login(first)
        clock.time.return_value += service.config.login_lockout_seconds
        for i in range(service.config.max_login_failures):
            response = await login(first, ACCOUNT if i % 2 else f"user{i}@example.com")
            assert response.headers["location"] == failure.headers["location"]
        assert verify.call_count == service.config.max_login_failures + 1
        verify.reset_mock()
        assert SESSION_COOKIE not in (await login(first, ACCOUNT, PASSWORD)).cookies
        assert SESSION_COOKIE not in (await login(first, "fresh@example.com")).cookies
        verify.assert_not_called()
        assert SESSION_COOKIE in (await login(second, ACCOUNT, PASSWORD)).cookies
        clock.time.return_value += service.config.login_lockout_seconds
        assert SESSION_COOKIE in (await login(first, ACCOUNT, PASSWORD)).cookies


async def test_bounded_password_work_and_dashboard_progress(signup_env, monkeypatch):
    http, _, _ = signup_env
    store = http.app.state.auth.store
    store.create_local_user(ACCOUNT, PASSWORD)
    loop_thread = threading.get_ident()
    started = asyncio.Queue()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    verify = store.verify_local_password

    def blocked(email, password):
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(started.put_nowait, email)
        assert release.wait(10)
        return verify(email, password)

    monkeypatch.setattr(store, "verify_local_password", blocked)
    async with client(http.app) as session:
        tasks = [
            asyncio.create_task(login(session, email))
            for email in (ACCOUNT, "other@example.com", "third@example.com")
        ]
        try:
            for _ in range(2):
                await asyncio.wait_for(started.get(), 3)
            assert (await session.get("/healthz")).json() == {"ok": True}
            assert started.empty()
        finally:
            release.set()
            responses = await asyncio.gather(*tasks)
        assert started.qsize() == 1
        assert len({r.headers["location"] for r in responses}) == 1


async def test_concurrent_source_reservations(signup_env, monkeypatch):
    http, _, _ = signup_env
    service = http.app.state.auth
    service.config = replace(service.config, max_login_failures=2)
    verify = Mock(return_value=None)
    monkeypatch.setattr(service.store, "verify_local_password", verify)
    async with client(http.app) as session:
        responses = await asyncio.gather(*(login(session, f"user{i}@example.com") for i in range(8)))
    assert verify.call_count == 2
    assert sum("Too+many" in r.headers["location"] for r in responses) == 6


def test_server_requires_explicit_proxy_addresses(monkeypatch):
    run = Mock()
    monkeypatch.setattr(web.uvicorn, "run", run)
    monkeypatch.setattr(web, "retain_logs", Mock())
    monkeypatch.setattr(web.logging.config, "dictConfig", Mock())
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    web.main()
    assert run.call_args.kwargs["forwarded_allow_ips"] == []
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.0.2.1, ::1")
    web.main()
    assert run.call_args.kwargs["forwarded_allow_ips"] == ["192.0.2.1", "::1"]
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    with pytest.raises(ValueError):
        web.main()


@pytest.mark.parametrize("peer,trusted", [("127.0.0.1", False), ("192.0.2.1", True)])
async def test_uvicorn_resolves_only_explicit_ingress(signup_env, peer, trusted):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    http, controller, _ = signup_env
    service = http.app.state.auth
    service.config = replace(service.config, max_login_failures=1)
    service.store.create_local_user(ACCOUNT, PASSWORD)
    app = ProxyHeadersMiddleware(http.app, trusted_hosts=["192.0.2.1"])
    transport = httpx.ASGITransport(app=app, client=(peer, 1234))
    async with httpx.AsyncClient(transport=transport, base_url=controller.base_url) as session:
        await login(session, "other@example.com")
        response = await login(session, ACCOUNT, PASSWORD)
        assert (SESSION_COOKIE in response.cookies) == trusted
