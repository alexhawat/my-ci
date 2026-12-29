import asyncio
import json
import sqlite3
import time
from unittest.mock import AsyncMock
from urllib.parse import urlparse

import pytest
from agent_editor_support import agent_editor_harness, agent_url, auth, materialize
from editor_support import PIPELINE, SETTINGS
from fastapi.testclient import TestClient

from localci.agent_service import AgentService
from localci.agent_tokens import (
    AgentTokenStore,
    hash_agent_secret,
    parse_agent_token,
    token_store_from_controller,
)
from localci.app import create_app
from localci.editor_model import review_revision

WORKFLOW = (
    "on: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hello\n"
)


def agent_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def mcp_headers(controller, token: str | None = None) -> dict:
    host = urlparse(controller.base_url).netloc
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "Host": host,
    }
    if token is not None:
        headers.update(agent_headers(token))
    return headers


_MCP_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1"},
    },
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    controller.store.discover(
        [
            {
                "full_name": "o/r",
                "private": True,
                "html_url": "https://github.com/o/r",
                "default_branch": "main",
            }
        ]
    )
    controller.store.execute(
        "UPDATE repos SET enabled=1,config=? WHERE name=?",
        (json.dumps({"enabled": True, "workflows": [".github/workflows/ci.yml"], "review": False}), "o/r"),
    )
    token_store = token_store_from_controller(controller)
    raw, _meta = token_store.create("test", ["read", "write-config", "write-runs"])
    with TestClient(
        app,
        headers={
            "Tailscale-User-Login": "owner@example.com",
            "Origin": controller.base_url,
            **agent_headers(raw),
        },
    ) as http:
        yield http, controller, raw, token_store


def test_token_create_verify_revoke(env):
    http, controller, raw, token_store = env
    token_store.revoke(json.loads(http.get("/api/agent-tokens").text)[0]["id"])
    assert token_store.verify(raw) is None


def test_mcp_http_requires_bearer(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": True})
    with TestClient(app, base_url=controller.base_url) as http:
        r = http.post("/agent/mcp/", json=_MCP_INIT, headers=mcp_headers(controller))
        assert r.status_code == 401


def test_mcp_http_addon_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": False})
    token_store = token_store_from_controller(controller)
    raw, _ = token_store.create("x", ["read"])
    with TestClient(app, base_url=controller.base_url) as http:
        r = http.post("/agent/mcp/", json=_MCP_INIT, headers=mcp_headers(controller, raw))
        assert r.status_code == 404


def test_mcp_http_tools_list(env):
    http, controller, raw, token_store = env
    headers = mcp_headers(controller, raw)
    assert http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
    tools = http.post(
        "/agent/mcp/",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers=headers,
    )
    assert tools.status_code == 200
    names = {t["name"] for t in tools.json()["result"]["tools"]}
    assert "list_repos" in names


def test_addon_disabled_returns_404(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": False, "agent_access": False})
    token_store = token_store_from_controller(controller)
    raw, _ = token_store.create("x", ["read"])
    with TestClient(app, headers=agent_headers(raw)) as http:
        assert http.get("/api/agent/v1/repos").status_code == 404


def test_addon_disabled_without_bearer_returns_404(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": False})
    with TestClient(app) as http:
        assert http.get("/api/agent/v1/repos").status_code == 404
        assert http.get("/api/agent/v1/openapi.json").status_code == 404


def test_scope_enforcement(env):
    http, controller, raw, token_store = env
    read_only, _ = token_store.create("read", ["read"])
    assert http.get("/api/agent/v1/repos", headers=agent_headers(read_only)).status_code == 200
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    assert http.post(f"/api/agent/v1/runs/{rid}/retry", headers=agent_headers(read_only)).status_code == 403


def test_api_repos_and_queue(env):
    http, controller, raw, token_store = env
    body = http.get("/api/agent/v1/repos").json()
    assert body[0]["name"] == "o/r"
    queue = http.get("/api/agent/v1/queue").json()
    assert "queued" in queue and "running" in queue


def test_agent_openapi_not_exposed(env):
    http, controller, raw, token_store = env
    assert http.get("/api/agent/v1/openapi.json").status_code == 404
    assert http.get("/api/agent/v1/docs").status_code == 404


def test_no_secret_leak_in_agent_payloads(env):
    http, controller, raw, token_store = env
    leaked = "super-secret-provider-value"
    controller.store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        (
            "o/r",
            "review:OPENAI_API_KEY",
            controller.cipher.encrypt(leaked.encode()).decode(),
        ),
    )
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    endpoints = [
        "/api/agent/v1/repos",
        f"/api/agent/v1/runs/{rid}",
        f"/api/agent/v1/runs/{rid}/review",
        f"/api/agent/v1/runs/{rid}/logs/meta",
        f"/api/agent/v1/runs/{rid}/logs",
        "/api/agent/v1/analytics/timing",
        "/api/agent/v1/analytics/slowest-steps",
        "/api/agent/v1/queue",
    ]
    blob = ""
    for path in endpoints:
        blob += http.get(path).text
    assert "ciphertext" not in blob.casefold()
    assert "private_key" not in blob
    assert "BEGIN RSA" not in blob
    assert leaked not in blob


def test_mcp_list_repos_via_service(env):
    http, controller, raw, token_store = env
    svc = AgentService(controller, frozenset({"read"}))
    payload = svc.list_repos()
    assert "ciphertext" not in json.dumps(payload)


def test_invalid_token_401(env):
    http, controller, raw, token_store = env
    assert http.get("/api/agent/v1/repos", headers=agent_headers("mci_invalid")).status_code == 401


def test_public_view_allows_benign_begin_in_title(env):
    http, controller, raw, token_store = env
    title = "Document -----BEGIN marker in PEM export"
    rid = controller.store.enqueue("o/r", _pr(title=title), {"workflows": []})
    body = http.get(f"/api/agent/v1/runs/{rid}").json()
    assert body["title"] == title


def test_public_view_strips_secret_keys():
    payload = AgentService.public_view(
        {"name": "o/r", "ciphertext": "hidden", "nested": {"private_key": "x"}}
    )
    assert payload == {"name": "o/r", "nested": {}}


def test_verify_rejects_legacy_format_without_hash(monkeypatch, tmp_path):
    store = AgentTokenStore(
        __import__("localci.store", fromlist=["Store"]).Store(tmp_path / "db"), b"pepper" * 4
    )
    calls = []
    monkeypatch.setattr(
        "localci.agent_tokens.hash_agent_secret",
        lambda *args, **kwargs: calls.append(1) or "deadbeef",
    )
    assert parse_agent_token("mci_onlylegacysecret") is None
    assert store.verify("mci_onlylegacysecret") is None
    assert calls == []


def test_verify_hashes_once_with_many_tokens(monkeypatch, tmp_path):
    from localci.store import Store

    token_store = AgentTokenStore(Store(tmp_path / "db"), b"pepper" * 4)
    raws = [token_store.create(f"t{i}", ["read"])[0] for i in range(5)]
    calls = []
    monkeypatch.setattr(
        "localci.agent_tokens.hash_agent_secret",
        lambda *args, **kwargs: calls.append(1) or hash_agent_secret(args[0], args[1]),
    )
    assert token_store.verify(raws[2]) is not None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_verify_async_delegates_to_thread(monkeypatch, tmp_path):
    from localci.store import Store

    token_store = AgentTokenStore(Store(tmp_path / "db"), b"pepper" * 4)
    raw, _ = token_store.create("async", ["read"])

    async def capture(fn, *args):
        return fn(*args)

    monkeypatch.setattr(asyncio, "to_thread", capture)
    verified = await token_store.verify_async(raw)
    assert verified is not None
    assert verified.name == "async"


def test_expired_token_rejected(env):
    http, controller, raw, token_store = env
    meta = token_store.list_tokens()[0]
    token_store.store.execute(
        "UPDATE agent_tokens SET expires_at=? WHERE id=?",
        (time.time() - 60, meta["id"]),
    )
    assert token_store.verify(raw) is None
    assert http.get("/api/agent/v1/repos", headers=agent_headers(raw)).status_code == 401


def test_revoke_via_dashboard_then_api_401(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": True})
    token_store = token_store_from_controller(controller)
    raw, meta = token_store.create("rev", ["read"])
    dash = {
        "Tailscale-User-Login": "owner@example.com",
        "Origin": controller.base_url,
    }
    with TestClient(app, headers=dash) as http:
        assert http.delete(f"/api/agent-tokens/{meta['id']}").status_code == 200
        assert http.get("/api/agent/v1/repos", headers=agent_headers(raw)).status_code == 401


def test_write_config_scope_patch_allowed_and_denied(env):
    http, controller, raw, token_store = env
    writer, _ = token_store.create("cfg", ["write-config"])
    read_only, _ = token_store.create("ro", ["read"])
    assert (
        http.patch(
            "/api/agent/v1/repos/o/r",
            headers=agent_headers(writer),
            json={"enabled": True},
        ).status_code
        == 200
    )
    assert (
        http.patch(
            "/api/agent/v1/repos/o/r",
            headers=agent_headers(read_only),
            json={"review": False},
        ).status_code
        == 403
    )


def test_write_runs_retry_allowed(env):
    http, controller, raw, token_store = env
    controller.github.request = AsyncMock(return_value=_pr())
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": [".github/workflows/ci.yml"]})
    controller.store.finish(rid, "failure", "fixture")
    assert http.post(f"/api/agent/v1/runs/{rid}/retry", headers=agent_headers(raw)).status_code == 200


def test_agent_retry_cannot_start_a_paused_pull_request(env):
    http, controller, raw, _ = env
    controller.github.request = AsyncMock(return_value=_pr())
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    controller.store.set_pr_paused("o/r", _pr()["number"], paused=True)
    result = http.post(f"/api/agent/v1/runs/{rid}/retry", headers=agent_headers(raw))
    assert result.status_code == 409 and "Resume" in result.json()["detail"]
    controller.github.request.assert_not_awaited()


def test_write_runs_denied_without_scope(env):
    http, controller, raw, token_store = env
    cfg_only, _ = token_store.create("cfg", ["write-config"])
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    assert http.post(f"/api/agent/v1/runs/{rid}/retry", headers=agent_headers(cfg_only)).status_code == 403


def test_mcp_tool_call_list_repos(env):
    http, controller, raw, token_store = env
    headers = mcp_headers(controller, raw)
    assert http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
    call = http.post(
        "/agent/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_repos", "arguments": {}},
        },
        headers=headers,
    )
    assert call.status_code == 200
    payload = json.loads(call.json()["result"]["content"][0]["text"])
    assert payload and payload[0]["name"] == "o/r"


def test_integrations_toggle_preserves_mergecraft(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    dash = {"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    with TestClient(app, headers=dash) as http:
        body = http.put("/api/integrations", json={"agent_access": False}).json()
    assert body["integrations"]["mergecraft"] is True
    assert body["integrations"]["agent_access"] is False


def test_v6_migration_revokes_legacy_salted_tokens(tmp_path):
    from localci.store import Store

    path = tmp_path / "localci.db"
    store = Store(path)
    store.close()
    created = time.time()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=5")
        db.execute(
            "INSERT INTO agent_tokens VALUES(?,?,?,?,?,?,?,?,NULL)",
            ("legacy", "old", '["read"]', "salted", "deadbeef", created, None, None),
        )
        db.commit()
    Store(path)
    row = Store(path).rows("SELECT revoked_at FROM agent_tokens WHERE id='legacy'")[0]
    assert row["revoked_at"] is not None


def test_audit_retention_caps_rows(monkeypatch, tmp_path):
    from localci.store import Store

    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_MAX_ROWS", "5")
    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_RETENTION_DAYS", "3650")
    store = Store(tmp_path / "db")
    token_store = AgentTokenStore(store, b"pepper" * 4)
    for i in range(12):
        token_store.audit(f"id{i}", "read", "/p", "")
    count = store.rows("SELECT COUNT(*) AS n FROM agent_token_audit")[0]["n"]
    assert count == 5


def test_agent_path_skips_tailscale_login(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": True})
    token_store = token_store_from_controller(controller)
    raw, _ = token_store.create("a", ["read"])
    with TestClient(app, headers=agent_headers(raw)) as http:
        assert http.get("/api/agent/v1/repos").status_code == 200


def _pr(n=1, title="Test"):
    return {
        "number": n,
        "title": title,
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": "o/r"}},
        "base": {"sha": "b" * 40, "repo": {"full_name": "o/r"}},
        "user": {"login": "o"},
    }


# ------------------------------------------------------------------------- lanes (spec §11)

LANE = {
    "id": "deps",
    "enabled": True,
    "staging_branch": "dep_test",
    "match": [{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}],
    "promote": {"enabled": True, "every_hours": 6},
}
ATTEMPT_ID = "b2" * 16
LANE_OPERATIONS = {
    # name: (scope, method, path)
    "list_lanes": ("read", "GET", "/api/agent/v1/lanes"),
    "get_lane_attempt": ("read", "GET", f"/api/agent/v1/lanes/attempts/{ATTEMPT_ID}"),
    "promote_lane": ("write-runs", "POST", "/api/agent/v1/repos/o/r/lanes/deps/promote"),
    "retry_lane_pr": ("write-runs", "POST", "/api/agent/v1/repos/o/r/lanes/deps/prs/155/retry"),
}


def lanes_env(env):
    """o/r with the example lane, a routed PR per state, one attempt; GitHub unreachable."""
    http, controller, raw, token_store = env
    saved = http.put(
        "/api/repos/o/r",
        json={"enabled": True, "workflows": [".github/workflows/ci.yml"], "lanes": [LANE]},
    )
    assert saved.status_code == 200
    for number, state in ((151, "waiting"), (152, "red"), (154, "green"), (155, "parked")):
        controller.store.upsert_lane_pr(
            "o/r",
            number,
            lane="deps",
            state=state,
            head="a" * 40,
            base="dep_test",
            reason=f"reason of {state}",
            title=f"Bump {number} <b>",
            author="dependabot[bot]",
        )
    controller.store.execute("UPDATE lane_prs SET fix_attempts=3 WHERE number=155")
    controller.store.execute(
        """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,klass,checks,
        summary,outcome,cost_usd,started,finished) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ATTEMPT_ID,
            "o/r",
            155,
            "deps",
            "fix",
            "a" * 40,
            "",
            "own",
            '["lint"]',
            "Pinned",
            "refused",
            0.3,
            1.0,
            2.0,
        ),
    )
    controller.github.request = AsyncMock(side_effect=AssertionError("no GitHub call"))
    controller.github.graphql = AsyncMock(side_effect=AssertionError("no GitHub call"))
    return http, controller, raw, token_store


def pr_request(controller, number=155) -> str:
    return controller.store.rows("SELECT request FROM lane_prs WHERE repo='o/r' AND number=?", (number,))[0][
        "request"
    ]


def test_agent_lanes_read_is_the_dashboards_payload(env):
    http, controller, raw, token_store = lanes_env(env)
    reader, _ = token_store.create("reader", ["read"])
    agent = http.get("/api/agent/v1/lanes", headers=agent_headers(reader))
    assert agent.status_code == 200
    dashboard = http.get("/api/lanes").json()
    assert agent.json() == dashboard
    (repo,) = agent.json()["repos"]
    assert [(pr["number"], pr["state"]) for pr in repo["prs"]] == [
        (151, "waiting"),
        (152, "red"),
        (154, "green"),
        (155, "parked"),
    ]
    attempt = http.get(f"/api/agent/v1/lanes/attempts/{ATTEMPT_ID}", headers=agent_headers(reader))
    assert attempt.status_code == 200
    assert attempt.json() == without_log(http.get(f"/api/lanes/attempts/{ATTEMPT_ID}").json(), 0)


def without_log(attempt: dict, size: int) -> dict:
    """The dashboard's attempt as the agent API gives it: no log, only its size."""
    assert "log" in attempt
    return {**{k: v for k, v in attempt.items() if k != "log"}, "log_bytes": size}


def test_agent_attempt_reads_carry_no_log_content(env):
    http, controller, raw, token_store = lanes_env(env)
    reader, _ = token_store.create("reader", ["read"])
    folder = controller.root / "lanes" / ATTEMPT_ID
    folder.mkdir(parents=True)
    text = "the fix agent printed an-unstored-environment-token here\n"
    (folder / "agent.log").write_text(text)
    size = len(text.encode())
    dashboard = http.get(f"/api/lanes/attempts/{ATTEMPT_ID}").json()
    assert "an-unstored-environment-token" in dashboard["log"]
    agent = http.get(f"/api/agent/v1/lanes/attempts/{ATTEMPT_ID}", headers=agent_headers(reader))
    assert agent.status_code == 200
    assert "an-unstored-environment-token" not in agent.text
    assert agent.json() == without_log(dashboard, size)
    result = mcp_call(http, controller, reader, "get_lane_attempt", {"attempt_id": ATTEMPT_ID})
    assert not result.get("isError")
    assert "an-unstored-environment-token" not in result["content"][0]["text"]
    assert json.loads(result["content"][0]["text"]) == without_log(dashboard, size)


@pytest.mark.parametrize("operation", sorted(LANE_OPERATIONS))
@pytest.mark.parametrize("scope", ["read", "write-config", "write-runs"])
def test_lane_operations_per_scope(env, operation, scope):
    http, controller, raw, token_store = lanes_env(env)
    token, _ = token_store.create(scope, [scope])
    needed, method, path = LANE_OPERATIONS[operation]
    response = http.request(method, path, headers=agent_headers(token))
    if scope == needed:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 403
        assert response.json() == {"detail": f"Scope {needed!r} required"}
    assert pr_request(controller) == ("retry" if operation == "retry_lane_pr" and scope == needed else "")


def test_agent_retry_sets_the_request_like_the_dashboard_and_nothing_else(env):
    http, controller, raw, token_store = lanes_env(env)
    runner, _ = token_store.create("runner", ["write-runs"])
    response = http.post("/api/agent/v1/repos/o/r/lanes/deps/prs/155/retry", headers=agent_headers(runner))
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "number": 155, "request": "retry"}
    row = controller.store.rows("SELECT state,fix_attempts FROM lane_prs WHERE number=155")[0]
    assert (row["state"], row["fix_attempts"]) == ("parked", 3)
    controller.github.request.assert_not_awaited()


def test_agent_lane_writes_refuse_what_the_dashboard_refuses(env):
    http, controller, raw, token_store = lanes_env(env)
    runner = agent_headers(token_store.create("runner", ["write-runs"])[0])
    waiting = http.post("/api/agent/v1/repos/o/r/lanes/deps/prs/151/retry", headers=runner)
    assert waiting.status_code == 409
    assert waiting.json() == {"detail": "Only a parked pull request can be retried"}
    for path, detail in (
        ("/api/agent/v1/repos/o/r/lanes/deps/prs/999/retry", "Unknown pull request"),
        ("/api/agent/v1/repos/o/r/lanes/nope/prs/155/retry", "Unknown lane"),
        ("/api/agent/v1/repos/o/r/lanes/nope/promote", "Unknown lane"),
        ("/api/agent/v1/repos/o/missing/lanes/deps/promote", "Unknown repository"),
    ):
        response = http.post(path, headers=runner)
        assert response.status_code == 404, path
        assert response.json() == {"detail": detail}, path
    reader = agent_headers(token_store.create("reader", ["read"])[0])
    missing = http.get(f"/api/agent/v1/lanes/attempts/{'f' * 32}", headers=reader)
    assert missing.status_code == 404
    assert pr_request(controller, 151) == "" and pr_request(controller) == ""


def test_pausing_and_releasing_stay_dashboard_only(env):
    http, controller, raw, token_store = lanes_env(env)
    for path in (
        "/api/agent/v1/repos/o/r/lanes/deps/pause",
        "/api/agent/v1/repos/o/r/lanes/deps/resume",
        "/api/agent/v1/repos/o/r/lanes/deps/prs/155/release",
    ):
        assert http.post(path, headers=agent_headers(raw)).status_code in (404, 405), path
    assert pr_request(controller) == ""
    assert json.loads(controller.store.repo("o/r")["config"])["lanes"][0]["paused"] is False


def test_lane_operations_add_no_scope():
    from localci.agent_tokens import VALID_SCOPES

    assert VALID_SCOPES == frozenset({"read", "write-config", "write-runs"})


def audit_rows(controller, token_id):
    return [
        (row["action"], row["path"], row["detail"])
        for row in controller.store.rows(
            "SELECT action,path,detail FROM agent_token_audit WHERE token_id=? ORDER BY id", (token_id,)
        )
    ]


def test_lane_operations_are_audited(env):
    http, controller, raw, token_store = lanes_env(env)
    reader, reader_meta = token_store.create("reader", ["read"])
    runner, runner_meta = token_store.create("runner", ["write-runs"])
    assert http.get("/api/agent/v1/lanes", headers=agent_headers(reader)).status_code == 200
    assert (
        http.get(f"/api/agent/v1/lanes/attempts/{ATTEMPT_ID}", headers=agent_headers(reader)).status_code
        == 200
    )
    assert (
        http.post("/api/agent/v1/repos/o/r/lanes/deps/promote", headers=agent_headers(runner)).status_code
        == 200
    )
    retried = http.post("/api/agent/v1/repos/o/r/lanes/deps/prs/155/retry", headers=agent_headers(runner))
    assert retried.status_code == 200
    assert audit_rows(controller, reader_meta["id"]) == [
        ("read", "/api/agent/v1/lanes", ""),
        ("read", f"/api/agent/v1/lanes/attempts/{ATTEMPT_ID}", ""),
    ]
    assert audit_rows(controller, runner_meta["id"]) == [
        ("write", "/api/agent/v1/repos/o/r/lanes/deps/promote", "lane promote"),
        ("write", "/api/agent/v1/repos/o/r/lanes/deps/prs/155/retry", "lane retry"),
    ]


def mcp_call(http, controller, token, name, arguments):
    headers = mcp_headers(controller, token)
    assert http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
    response = http.post(
        "/agent/mcp/",
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers,
    )
    assert response.status_code == 200
    return response.json()["result"]


def test_mcp_lists_the_four_lane_tools_and_no_pause_or_release(env):
    http, controller, raw, token_store = env
    headers = mcp_headers(controller, raw)
    assert http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
    tools = http.post(
        "/agent/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, headers=headers
    )
    listed = {tool["name"]: tool for tool in tools.json()["result"]["tools"]}
    assert {"list_lanes", "get_lane_attempt", "promote_lane", "retry_lane_pr"} <= set(listed)
    assert not [name for name in listed if "pause" in name or "release" in name or "resume" in name]
    assert set(listed["get_lane_attempt"]["inputSchema"]["properties"]) == {"attempt_id"}
    assert set(listed["promote_lane"]["inputSchema"]["properties"]) == {"repo", "lane"}
    assert set(listed["retry_lane_pr"]["inputSchema"]["properties"]) == {"repo", "lane", "number"}
    assert set(listed["list_lanes"]["inputSchema"].get("properties", {})) == set()


def test_mcp_list_lanes_returns_the_same_prs_and_states_for_a_read_token(env):
    """The plan's done-when, agent half."""
    http, controller, raw, token_store = lanes_env(env)
    reader, _ = token_store.create("reader", ["read"])
    result = mcp_call(http, controller, reader, "list_lanes", {})
    assert not result.get("isError")
    payload = json.loads(result["content"][0]["text"])
    assert payload == http.get("/api/lanes").json()
    (repo,) = payload["repos"]
    assert [(pr["number"], pr["state"], pr["title"]) for pr in repo["prs"]] == [
        (151, "waiting", "Bump 151 <b>"),
        (152, "red", "Bump 152 <b>"),
        (154, "green", "Bump 154 <b>"),
        (155, "parked", "Bump 155 <b>"),
    ]


def test_mcp_get_lane_attempt_is_the_dashboards_without_its_log(env):
    http, controller, raw, token_store = lanes_env(env)
    reader, _ = token_store.create("reader", ["read"])
    result = mcp_call(http, controller, reader, "get_lane_attempt", {"attempt_id": ATTEMPT_ID})
    assert not result.get("isError")
    assert json.loads(result["content"][0]["text"]) == without_log(
        http.get(f"/api/lanes/attempts/{ATTEMPT_ID}").json(), 0
    )


def test_mcp_lane_writes_need_write_runs(env):
    http, controller, raw, token_store = lanes_env(env)
    reader, _ = token_store.create("reader", ["read"])
    config, _ = token_store.create("config", ["write-config"])
    runner, _ = token_store.create("runner", ["write-runs"])
    arguments = {"repo": "o/r", "lane": "deps", "number": 155}
    for token in (reader, config):
        assert mcp_call(http, controller, token, "retry_lane_pr", arguments).get("isError") is True
        assert (
            mcp_call(http, controller, token, "promote_lane", {"repo": "o/r", "lane": "deps"}).get("isError")
            is True
        )
    assert pr_request(controller) == ""
    retried = mcp_call(http, controller, runner, "retry_lane_pr", arguments)
    assert not retried.get("isError")
    assert json.loads(retried["content"][0]["text"]) == {"lane": "deps", "number": 155, "request": "retry"}
    assert pr_request(controller) == "retry"
    assert not mcp_call(http, controller, runner, "promote_lane", {"repo": "o/r", "lane": "deps"}).get(
        "isError"
    )
    # Reads need read: a write-runs-only token cannot list lanes.
    assert mcp_call(http, controller, runner, "list_lanes", {}).get("isError") is True
    controller.github.request.assert_not_awaited()


def test_agent_lanes_read_carries_the_live_attempts_promotions_and_pauses(env):
    http, controller, raw, token_store = lanes_env(env)
    controller.store.add_lane_promotion(
        "o/r",
        lane="deps",
        branch="promote/dep_test-1",
        number=170,
        head="d" * 40,
        state="merged",
        included=[154],
        created=10.0,
        finished=20.0,
    )
    assert controller.store.pause_lane("o/r", "deps", reason="staging branch <b>conflicts</b>") is True
    controller.store.request_lane_promotion("o/r", "deps")
    reader, _ = token_store.create("reader", ["read"])
    agent = http.get("/api/agent/v1/lanes", headers=agent_headers(reader)).json()
    assert agent == http.get("/api/lanes").json()
    (repo,) = agent["repos"]
    assert [a["id"] for a in next(pr for pr in repo["prs"] if pr["number"] == 155)["attempts"]] == [
        ATTEMPT_ID
    ]
    assert [(p["number"], p["state"], p["included"]) for p in repo["promotions"]] == [(170, "merged", [154])]
    assert repo["paused_reasons"]["deps"]["reason"] == "staging branch <b>conflicts</b>"
    assert repo["promote_requested"] == {"deps": True}


def test_agent_promote_is_refused_for_a_lane_that_is_off(env):
    http, controller, raw, token_store = lanes_env(env)
    lane = {**LANE, "enabled": False, "promote": {"enabled": True}}
    assert http.put("/api/repos/o/r", json={"lanes": [lane]}).status_code == 200
    runner, _ = token_store.create("runner", ["write-runs"])
    response = http.post("/api/agent/v1/repos/o/r/lanes/deps/promote", headers=agent_headers(runner))
    assert response.status_code == 409
    assert response.json() == {"detail": "Lane deps is off"}
    assert controller.store.lane_promotion_requests("o/r") == set()


# ------------------------------------------------ editor review pipeline (plan 0008)


def test_mcp_lists_the_two_review_pipeline_tools_and_no_forbidden_name(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        raw, _ = env.token(["read", "write-config"], "mcp")
        headers = mcp_headers(env.controller, raw)
        assert env.http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
        tools = env.http.post(
            "/agent/mcp/",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=headers,
        )
        listed = {tool["name"]: tool for tool in tools.json()["result"]["tools"]}
        assert {"get_review_pipeline", "set_review_pipeline"} <= set(listed)
        assert set(listed["get_review_pipeline"]["inputSchema"]["properties"]) == {"repo"}
        assert set(listed["set_review_pipeline"]["inputSchema"]["properties"]) == {
            "repo",
            "revision",
            "settings",
            "pipeline",
        }
        forbidden = ("secret", "key", "pull", "try", "compute")
        new_tools = {"get_review_pipeline", "set_review_pipeline"}
        assert not [name for name in new_tools if any(word in name for word in forbidden)]


@pytest.mark.parametrize("repo", ["o", "o/r/extra", "/o/r", "o/r\n", "o//r"])
def test_mcp_review_pipeline_repo_must_be_owner_slash_name(tmp_path, monkeypatch, repo):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        raw, _ = env.token(["read", "write-config"], "mcp")
        for name, arguments in (
            ("get_review_pipeline", {"repo": repo}),
            (
                "set_review_pipeline",
                {"repo": repo, "revision": "0" * 16, "settings": SETTINGS, "pipeline": PIPELINE},
            ),
        ):
            result = mcp_call(env.http, env.controller, raw, name, arguments)
            assert result.get("isError") is True
            assert "owner/name" in result["content"][0]["text"]
        assert env.controller.store.editor_audit("o/r") == []


def test_mcp_get_review_pipeline_is_the_http_answer(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        raw, _ = env.token(["read"], "reader")
        http_answer = env.http.get(agent_url("o/r"), headers=auth(raw))
        assert http_answer.status_code == 200
        result = mcp_call(env.http, env.controller, raw, "get_review_pipeline", {"repo": "o/r"})
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"]) == http_answer.json()


def test_mcp_set_review_pipeline_needs_write_config_and_saves(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        controller = env.controller
        materialize(controller, "o/r")
        revision = review_revision(json.loads(controller.store.repo("o/r")["config"]))
        arguments = {
            "repo": "o/r",
            "revision": revision,
            "settings": SETTINGS,
            "pipeline": PIPELINE,
        }
        reader, _ = env.token(["read"], "reader")
        reader_result = mcp_call(env.http, env.controller, reader, "set_review_pipeline", arguments)
        assert reader_result.get("isError") is True
        assert "Scope 'write-config' required" in reader_result["content"][0]["text"]
        assert controller.store.editor_audit("o/r") == []

        writer, meta = env.token(["write-config"], "writer")
        result = mcp_call(env.http, env.controller, writer, "set_review_pipeline", arguments)
        assert not result.get("isError"), result
        saved = json.loads(result["content"][0]["text"])
        assert set(saved) == {"revision"}
        assert saved["revision"] == review_revision(json.loads(controller.store.repo("o/r")["config"]))
        assert json.loads(controller.store.repo("o/r")["config"])["review_pipeline"] == PIPELINE
        rows = controller.store.editor_audit("o/r")
        assert [(row["action"], row["result"]) for row in rows] == [("save-review", "ok")]
        assert rows[0]["actor"] == f"agent:{meta['id']}"


def test_editor_routes_add_no_new_scope():
    from localci.agent_tokens import VALID_SCOPES

    assert VALID_SCOPES == frozenset({"read", "write-config", "write-runs"})


def test_mcp_review_pipeline_tools_are_absent_with_mergecraft_off(tmp_path, monkeypatch):
    """The mergeCraft add-on gates the MCP tools too: off is the unknown-path refusal (D3)."""
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read", "write-config"], "all")
        before = json.loads(env.controller.store.repo("o/r")["config"])
        revision = review_revision(before)
        for name, arguments in (
            ("get_review_pipeline", {"repo": "o/r"}),
            (
                "set_review_pipeline",
                {"repo": "o/r", "revision": revision, "settings": SETTINGS, "pipeline": PIPELINE},
            ),
        ):
            result = mcp_call(env.http, env.controller, raw, name, arguments)
            assert result.get("isError") is True
            assert "Not Found" in result["content"][0]["text"]
        assert env.controller.store.editor_audit("o/r") == []
        assert json.loads(env.controller.store.repo("o/r")["config"]) == before
