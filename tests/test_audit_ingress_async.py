"""Ingress identity and event loop regressions using disposable services."""

import asyncio
import json
import sys
import threading
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from test_agent_logs_analytics import _insert_run, _write_log
from test_agent_logs_analytics import env as env
from test_audit_request_limits import ACCOUNT, PASSWORD
from test_auth import signup_env as signup_env
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from localci import agent_diagnostics, agent_mcp, git_mirror, web, workflow_audit
from localci.auth_session import SESSION_COOKIE


@pytest.mark.parametrize("peer", ["192.0.2.1", "2001:db8::1", "127.0.0.1", None])
async def test_ingress_source_budget(signup_env, monkeypatch, peer):
    http, controller, _ = signup_env
    auth = http.app.state.auth
    auth.config = replace(auth.config, max_login_failures=1)
    auth.store.create_local_user(ACCOUNT, PASSWORD)
    clock = Mock()
    clock.time.return_value = 2_000_000_000
    monkeypatch.setattr("localci.auth_store.time", clock)
    trusted = ["192.0.2.1", "2001:db8::1"]
    app = ProxyHeadersMiddleware(http.app, trusted_hosts=trusted)
    transport = httpx.ASGITransport(app=app, client=(peer, 1234) if peer else None)
    async with httpx.AsyncClient(transport=transport, base_url=controller.base_url) as session:

        async def attempt(source, password=PASSWORD):
            response = await session.post(
                "/auth/login",
                headers={"X-Forwarded-For": source},
                data={"email": ACCOUNT, "password": password},
            )
            return SESSION_COOKIE in response.cookies

        assert not await attempt("2001:db8::5", "wrong")
        assert not await attempt("203.0.113.8, 2001:db8::5, 192.0.2.1")
        assert await attempt("203.0.113.7") == (peer in trusted)
        session.cookies.clear()
        clock.time.return_value += auth.config.login_lockout_seconds
        assert await attempt("2001:db8::5")


@pytest.mark.parametrize("value", ["*", "192.0.2.0/24", "192.0.2.1,proxy"])
def test_invalid_trust_list(monkeypatch, value):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", value)
    monkeypatch.setattr(web, "retain_logs", Mock())
    monkeypatch.setattr(web.logging.config, "dictConfig", Mock())
    monkeypatch.setattr(web.uvicorn, "run", Mock())
    with pytest.raises(ValueError):
        web.main()
    web.uvicorn.run.assert_not_called()


def heartbeat(monkeypatch, target, name):
    loop = asyncio.get_running_loop()
    original = getattr(target, name)
    observed = threading.Event()

    def held(*args, **kwargs):
        observed.clear()
        loop.call_soon_threadsafe(observed.set)
        assert observed.wait(2), f"{name} blocked the event loop"
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, held)
    return observed


@pytest.mark.parametrize("tool", ["get_run_log", "get_timing_stats", "get_slowest_steps"])
async def test_mcp_heartbeat(env, monkeypatch, tool):
    _, controller, raw, _, tokens = env
    tools = {}
    monkeypatch.setattr(
        agent_mcp.MCPServer, "tool", lambda self, name, **kw: lambda fn: tools.setdefault(name, fn)
    )
    agent_mcp.build_mcp_app(controller, tokens, lambda: True)
    verified = tokens.verify(raw)
    args = {}
    if tool == "get_run_log":
        rid = _insert_run(controller.store)
        _write_log(controller.root, rid, "example")
        args["run_id"] = rid
        seen = heartbeat(monkeypatch, agent_diagnostics, "open_log")
    else:
        seen = heartbeat(monkeypatch, controller.store, "rows")
    token = agent_mcp._agent_token.set(verified)
    try:
        assert json.loads(await tools[tool](**args))
        assert seen.is_set()
    finally:
        agent_mcp._agent_token.reset(token)


async def test_audit_cache_heartbeat(env, monkeypatch):
    http, controller, *_ = env
    workflow_audit.save_cached(controller.store, "o/r", {"ok": True})
    seen = heartbeat(monkeypatch, workflow_audit, "load_cached")
    endpoint = next(route.endpoint for route in http.app.routes if route.name == "workflow_audit_get")
    assert await endpoint("o", "r") == {"ok": True}
    assert seen.is_set()


async def ok(*args, **kwargs):
    return 0, ""


def options(root, repo="o/r"):
    return dict(data_root=root, repo=repo, head="a" * 40, base="b" * 40, git_env={})


async def test_rebuild_heartbeat(tmp_path, monkeypatch):
    mirror = git_mirror.mirror_path(tmp_path, "o/r")
    mirror.mkdir(parents=True)
    (mirror / "HEAD").touch()

    async def command(*args, **kwargs):
        return int("--prune" in args), ""

    seen = heartbeat(monkeypatch, git_mirror.shutil, "rmtree")
    await git_mirror.ensure_mirror(command, **options(tmp_path))
    assert seen.is_set()


@pytest.mark.parametrize("network", [True, False])
async def test_stale_checkout(tmp_path, monkeypatch, network):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    seen = heartbeat(monkeypatch, git_mirror.shutil, "rmtree")
    kwargs = options(tmp_path)
    if network:
        kwargs.pop("data_root")
        await git_mirror.checkout_from_network(ok, checkout=checkout, **kwargs)
    else:
        await git_mirror.checkout_from_mirror(ok, checkout=checkout, **kwargs)
    assert seen.is_set() and not checkout.exists()


async def test_cleanup_error_releases_lock(tmp_path, monkeypatch):
    mirror = git_mirror.mirror_path(tmp_path, "o/r")
    mirror.mkdir(parents=True)
    with monkeypatch.context() as patch:
        patch.setattr(git_mirror.shutil, "rmtree", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            await git_mirror.ensure_mirror(ok, **options(tmp_path))
    await asyncio.wait_for(git_mirror.ensure_mirror(ok, **options(tmp_path)), 5)


@pytest.mark.parametrize("fails", [True, False])
async def test_cancel_rebuild_retains_both_locks(tmp_path, monkeypatch, fails):
    mirror = git_mirror.mirror_path(tmp_path, "o/r")
    mirror.mkdir(parents=True)
    (mirror / "HEAD").touch()
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    remove = git_mirror.shutil.rmtree

    def blocked(path):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(15)
        if fails:
            raise PermissionError
        remove(path)

    async def broken(*args, **kwargs):
        return 1, ""

    monkeypatch.setattr(git_mirror.shutil, "rmtree", blocked)
    task = asyncio.create_task(git_mirror.ensure_mirror(broken, **options(tmp_path)))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        peer = asyncio.create_task(git_mirror.ensure_mirror(ok, **options(tmp_path)))
        await asyncio.wait_for(git_mirror.ensure_mirror(ok, **options(tmp_path, "o/other")), 5)
        task.cancel()
        # A separate worker must also find the shared lock busy during deletion.
        probe = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            """
import fcntl, sys
with open(sys.argv[1], "a+") as handle:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    sys.exit(1)
""",
            str(mirror.parent / ".r.git.lock"),
        )
        assert await asyncio.wait_for(probe.wait(), 5) == 0
        assert not peer.done() and not task.done()
        assert git_mirror._async_lock("o/r").locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert isinstance(caught.value.__cause__, PermissionError) == fails
    assert await asyncio.wait_for(peer, 5) == mirror


async def test_waiting_worker_reuses_peer_repair(tmp_path, monkeypatch):
    mirror = git_mirror.mirror_path(tmp_path, "o/r")
    mirror.mkdir(parents=True)
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import fcntl, sys
from pathlib import Path
mirror = Path(sys.argv[1])
with (mirror.parent / ".r.git.lock").open("a+") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print("locked", flush=True)
    input()
    (mirror / "HEAD").write_text("repaired")
""",
        str(mirror),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    contended = asyncio.Event()
    lock = git_mirror.fcntl.flock

    def observe(*args):
        try:
            lock(*args)
        except BlockingIOError:
            contended.set()
            raise

    monkeypatch.setattr(git_mirror.fcntl, "flock", observe)
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 5) == b"locked\n"
        waiter = asyncio.create_task(git_mirror.ensure_mirror(ok, **options(tmp_path)))
        await asyncio.wait_for(contended.wait(), 5)
    finally:
        await asyncio.wait_for(child.communicate(b"repair\n"), 5)
    assert child.returncode == 0
    assert await asyncio.wait_for(waiter, 5) == mirror
    assert (mirror / "HEAD").read_text() == "repaired"
