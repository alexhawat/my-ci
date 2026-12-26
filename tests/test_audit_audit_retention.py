"""Agent history must survive unauthenticated traffic across both transports."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from test_agent_access import _MCP_INIT, agent_headers, mcp_headers

from localci.agent_tokens import token_store_from_controller
from localci.app import create_app
from localci.request_limits import MAX_AGENT_BODY_BYTES

REST = "/api/agent/v1/repos"
MCP = "/agent/mcp/"


@pytest.fixture
def access(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_MAX_ROWS", "2")
    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_RETENTION_DAYS", "0")
    stores = []

    def capture(controller):
        tokens = token_store_from_controller(controller)
        stores.append(tokens)
        return tokens

    monkeypatch.setattr("localci.app.token_store_from_controller", capture)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"agent_access": True})
    (tokens,) = stores
    raw, meta = tokens.create("fixture", ["read"])
    with TestClient(app) as client:
        yield client, controller, tokens, raw, meta["id"]


def history(tokens):
    return [
        tuple(row.values())
        for row in tokens.store.rows("SELECT token_id,action,path,detail FROM agent_token_audit ORDER BY id")
    ]


@pytest.mark.parametrize("path", [REST, MCP])
def test_anonymous_traffic_cannot_displace_history(access, path, caplog):
    client, _, tokens, raw, token_id = access
    assert client.get(REST, headers=agent_headers(raw)).status_code == 200
    assert tokens.revoke(token_id)
    for credential in (f"Bearer {raw}", None, "Bearer fixture-secret", "Basic fixture-other", "Bearer "):
        headers = {"Authorization": credential} if credential else {}
        response = client.request("GET" if path == REST else "POST", path, headers=headers)
        assert response.status_code == 401
        if credential:
            assert all(
                value not in response.text + caplog.text for value in (raw, "fixture-secret", "fixture-other")
            )
    assert history(tokens) == [(token_id, "read", REST, "")]
    assert tokens.anonymous_denials == 5


@pytest.mark.parametrize("path", [REST, MCP])
def test_overflow_before_route_dispatch(access, path):
    client, _, tokens, raw, token_id = access
    for credential in (raw, None, "fixture-secret"):
        response = client.post(
            path,
            headers=agent_headers(credential) if credential else {},
            content=b"x" * (MAX_AGENT_BODY_BYTES + 1),
        )
        assert response.status_code == 413
        if credential:
            assert credential not in response.text
    assert history(tokens) == [(token_id, "denied", path, "request too large")]
    assert tokens.anonymous_denials == 2


def test_authenticated_eviction_and_mcp_granularity(access):
    client, controller, tokens, raw, token_id = access
    assert client.get(REST, headers=agent_headers(raw)).status_code == 200
    headers = mcp_headers(controller, raw)
    assert client.post(MCP, json=_MCP_INIT, headers=headers).status_code == 200
    assert history(tokens) == [(token_id, "read", REST, ""), (token_id, "auth", MCP, "mcp")]
    assert client.get(REST, headers=agent_headers(raw)).status_code == 200
    assert history(tokens) == [(token_id, "auth", MCP, "mcp"), (token_id, "read", REST, "")]


def test_age_expiry_without_row_cap(access, monkeypatch):
    _, _, tokens, _, token_id = access
    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_MAX_ROWS", "0")
    monkeypatch.setenv("LOCALCI_AGENT_AUDIT_RETENTION_DAYS", "1")
    with patch("localci.agent_tokens.time") as clock:
        for timestamp in (1, 2, 86402):
            clock.time.return_value = timestamp
            tokens.audit(token_id, "read", f"/{timestamp}")
    assert history(tokens) == [(token_id, "read", "/2", ""), (token_id, "read", "/86402", "")]


def test_denial_warning_is_rate_limited_across_transports(access, caplog):
    client, _, tokens, _, _ = access
    with patch("localci.agent_tokens.time") as clock:
        clock.monotonic.return_value = 10
        assert client.get(REST).status_code == 401
        clock.monotonic.return_value = 69
        assert client.post(MCP).status_code == 401
        clock.monotonic.return_value = 70
        assert client.get(REST).status_code == 401
    assert tokens.anonymous_denials == 3
    assert [r.message for r in caplog.records if r.name == "localci.agent_tokens"] == [
        "Anonymous agent access denied (1 since startup)",
        "Anonymous agent access denied (3 since startup)",
    ]
    assert history(tokens) == []
