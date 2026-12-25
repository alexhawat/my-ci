"""Exercise authentication and agent entry points through the dashboard app."""

import json
import secrets

import pytest
from fastapi.testclient import TestClient

from localci.agent_tokens import token_store_from_controller
from localci.app import create_app


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.delenv("MYCI_GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("MYCI_GITHUB_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    with TestClient(app, base_url=controller.base_url, follow_redirects=False) as http:
        yield http, controller


def test_local_login_without_github(dashboard):
    http, _ = dashboard
    assert http.get("/auth/login").status_code == 200
    assert http.get("/auth/github").status_code == 404
    assert http.get("/auth/github/callback").status_code == 404


def test_agent_read_access_across_transports(dashboard):
    http, controller = dashboard
    controller.store.save_integrations({"agent_access": True})
    tokens = token_store_from_controller(controller)
    raw, metadata = tokens.create("fixture", ["read"])
    http.headers["Authorization"] = f"Bearer {raw}"
    runs = "/api/agent/v1/runs"
    response = http.get(runs, params={"state": "queued", "limit": 1})
    assert response.status_code == 200
    assert response.json() == []
    assert http.get(f"{runs}/invalid").status_code == 404

    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_runs", "arguments": {"state": "queued", "limit": 1}},
    }
    http.headers["Accept"] = "application/json, text/event-stream"
    result = http.post("/agent/mcp/", json=call)
    assert result.status_code == 200
    assert json.loads(result.json()["result"]["content"][0]["text"]) == response.json()

    tokens.revoke(metadata["id"])
    assert http.get(runs).status_code == 401
    assert http.post("/agent/mcp/", json=call).status_code == 401


def test_dashboard_login_preserves_query_for_html_only(dashboard):
    http, _ = dashboard
    target = "/?state=queued&limit=1"
    redirect = http.get(target, headers={"Accept": "text/html"})
    assert redirect.status_code == 302
    assert redirect.headers["location"] == "/auth/login?next=%2F%3Fstate%3Dqueued%26limit%3D1"
    assert http.get(target, headers={"Accept": "application/json"}).status_code == 401
