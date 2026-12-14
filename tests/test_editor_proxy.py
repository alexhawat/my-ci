"""The proxy to the editor's socket (plan 0003, W1.4-W1.6; spec §6, D4-D9)."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from editor_stub import CSP, EditorStub
from fastapi.testclient import TestClient

BASE_URL = "http://localhost:8787"
LOGIN = "owner@example.com"
DASHBOARD_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
POST_HEADERS = {
    "Origin": BASE_URL,
    "Tailscale-User-Login": LOGIN,
    "Cookie": "myci_session=browser-cookie",
    "X-CSRF-Token": "browser-csrf",
    "X-Planted": "must-not-cross",
}
COMPUTE = {
    "check": "/api/hosted/check",
    "edit": "/api/hosted/edit",
    "view": "/api/hosted/view",
    "route": "/api/hosted/route",
    "stage-schema": "/api/hosted/stages/schema",
    "stage-render": "/api/hosted/stages/render",
    "stage-parse": "/api/hosted/stages/parse",
}
BODIES = {
    "check": {"configText": None},
    "edit": {"configText": None, "operations": []},
    "view": {"effective": {}, "settings": {}, "pipeline": [], "baseIssues": []},
    "route": {"operations": [], "origins": {"agents": {}, "keys": {}}},
    "stage-schema": {"id": "my-ci"},
    "stage-render": {"stage": "my-ci", "value": {}},
    "stage-parse": {"stage": "my-ci", "text": ""},
}


def token() -> str:
    return "sekrit-hosted-token"


@contextmanager
def editor_app(
    tmp_path,
    monkeypatch,
    *,
    mergecraft: bool = True,
    auth: bool = False,
    tailscale: str | None = LOGIN,
    timeout: float | None = None,
    **stub_options,
):
    from localci import editor_proxy
    from localci.app import create_app

    if timeout is not None:
        monkeypatch.setattr(editor_proxy, "TIMEOUT_SECONDS", timeout)
    directory = tmp_path / "editor"
    stub = EditorStub(directory, token=token(), **stub_options).start()
    monkeypatch.setenv("LOCALCI_URL", BASE_URL)
    monkeypatch.setenv("LOCALCI_EDITOR_DIR", str(stub.directory))
    if auth:
        monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
        monkeypatch.setenv("MYCI_SESSION_SECRET", "session-secret-" + "x" * 20)
        monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    else:
        monkeypatch.delenv("MYCI_AUTH_ENABLED", raising=False)
    if tailscale is None:
        monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    else:
        monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", tailscale)
    app = create_app(tmp_path / "data")
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": mergecraft, "agent_access": False})
    with TestClient(app, base_url=BASE_URL) as http:
        yield SimpleNamespace(http=http, stub=stub, app=app, controller=controller, directory=stub.directory)
    stub.stop()


def forwarded(stub: EditorStub) -> list:
    """Requests the proxy forwarded (the state probe is not a forwarded call)."""
    return [call for call in stub.requests if call.path != "/api/hosted/meta"]


@pytest.mark.parametrize("name", sorted(COMPUTE))
def test_every_compute_name_reaches_its_route_with_two_headers(tmp_path, monkeypatch, name):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            f"/api/editor/v1/compute/{name}", json=BODIES[name], headers=POST_HEADERS
        )
        assert response.status_code == 200, response.text
        [call] = [c for c in forwarded(harness.stub) if c.path == COMPUTE[name]]
        assert call.method == "POST"
        assert call.headers["authorization"] == f"Bearer {token()}"
        assert call.headers["content-type"] == "application/json"
        assert json.loads(call.body) == BODIES[name]
        for forbidden in ("cookie", "x-csrf-token", "origin", "tailscale-user-login", "x-planted"):
            assert forbidden not in call.headers


def test_meta_is_a_get_with_no_body(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.get("/api/editor/v1/compute/meta", headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code == 200
        assert response.json()["contract"] == 2
        calls = harness.stub.calls("/api/hosted/meta")
        assert len(calls) == 2  # the state probe and the forwarded GET
        call = calls[-1]
        assert call.method == "GET"
        assert call.body == b""
        assert all(entry.headers["authorization"] == f"Bearer {token()}" for entry in calls)
        assert "cookie" not in call.headers


def test_stage_schema_carries_its_id_in_the_body(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/stage-schema", json={"id": "my-ci"}, headers=POST_HEADERS
        )
        assert response.status_code == 200
        [call] = forwarded(harness.stub)
        assert call.path == "/api/hosted/stages/schema"
        assert json.loads(call.body) == {"id": "my-ci"}


@pytest.mark.parametrize("bad", ["my-ci2", "a/b", "a" * 32, "My-ci", ""])
def test_an_invalid_stage_id_is_refused(tmp_path, monkeypatch, bad):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/stage-schema", json={"id": bad}, headers=POST_HEADERS
        )
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert forwarded(harness.stub) == []


def test_an_unknown_compute_name_is_404_and_nothing_is_forwarded(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post("/api/editor/v1/compute/unknown", json={}, headers=POST_HEADERS)
        assert response.status_code == 404
        assert response.json()["code"] == "unknown-compute"
        assert forwarded(harness.stub) == []


@pytest.mark.parametrize(("name", "case"), [("plan", "plan-two-levels"), ("catalog", "catalog-init")])
@pytest.mark.xfail(reason="green after W2: the proxy map gains plan and catalog", strict=False)
def test_plan_and_catalog_reach_their_recorded_upstream_paths(tmp_path, monkeypatch, name, case):
    from pathlib import Path

    directory = Path(__file__).parent / "fixtures" / "editor-contract" / "mergecraft" / "compute"
    request = json.loads((directory / f"{case}.request.json").read_text())
    answer = json.loads((directory / f"{case}.answer.json").read_text())
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            f"/api/editor/v1/compute/{name}", json=request["body"], headers=POST_HEADERS
        )
        assert response.status_code == 200, response.text
        [call] = [call for call in forwarded(harness.stub) if call.path == request["path"]]
        assert call.method == "POST"
        assert call.headers["authorization"] == f"Bearer {token()}"
        assert call.headers["content-type"] == "application/json"
        assert json.loads(call.body) == request["body"]
        for forbidden in ("cookie", "x-csrf-token", "origin", "tailscale-user-login", "x-planted"):
            assert forbidden not in call.headers
        assert response.json() == answer["body"]


def test_a_non_json_body_is_415(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check",
            content=b"{}",
            headers={**POST_HEADERS, "Content-Type": "text/plain"},
        )
        assert response.status_code == 415
        assert response.json()["code"] == "not-json"
        assert forwarded(harness.stub) == []


def test_a_body_over_one_mib_is_413(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check",
            content=b"x" * (1024 * 1024 + 1),
            headers={**POST_HEADERS, "Content-Type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json()["code"] == "too-large"
        assert forwarded(harness.stub) == []


def test_a_slow_editor_is_503(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, slow_seconds=0.5, timeout=0.05) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert response.status_code == 503
        assert response.json()["code"] == "editor-unavailable"


def test_an_answer_over_eight_mib_is_502(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, oversized_bytes=8 * 1024 * 1024 + 1) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert response.status_code == 502
        assert response.json()["code"] == "editor-bad-answer"


def test_an_upstream_refusal_passes_through_unchanged(tmp_path, monkeypatch):
    body = {"error": {"code": "conflict", "message": "the base moved"}}
    with editor_app(tmp_path, monkeypatch, answer_status=409, answer_body=body) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert response.status_code == 409
        assert response.json() == body
        assert response.headers["content-type"] == "application/json"
        assert "x-upstream" not in response.headers
        assert "set-cookie" not in response.headers


def test_a_wrong_origin_is_refused_before_the_socket_is_touched(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check",
            json={"configText": None},
            headers={**POST_HEADERS, "Origin": "https://attacker.example"},
        )
        assert response.status_code == 403
        assert harness.stub.requests == []


def test_a_missing_csrf_token_is_refused_before_the_socket_is_touched(tmp_path, monkeypatch):
    from localci.auth_session import CSRF_COOKIE, SESSION_COOKIE, sign_session_cookie

    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as harness:
        auth = harness.app.state.auth
        session = auth.store.create_session("user-1", ttl=3600)
        cookies = {
            SESSION_COOKIE: sign_session_cookie(auth.config.session_secret, session.id),
            CSRF_COOKIE: session.csrf_token,
        }
        response = harness.http.post(
            "/api/editor/v1/compute/check",
            json={"configText": None},
            cookies=cookies,
            headers={"Origin": BASE_URL},
        )
        assert response.status_code == 403
        assert harness.stub.requests == []
        accepted = harness.http.post(
            "/api/editor/v1/compute/check",
            json={"configText": None},
            cookies=cookies,
            headers={"Origin": BASE_URL, "X-CSRF-Token": session.csrf_token},
        )
        assert accepted.status_code == 200


def test_an_agent_bearer_token_does_not_open_compute(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as harness:
        response = harness.http.post(
            "/api/editor/v1/compute/check",
            json={"configText": None},
            headers={"Authorization": "Bearer agent-token", "Origin": BASE_URL},
        )
        assert response.status_code == 401
        assert harness.stub.requests == []


def test_static_files_carry_the_upstream_policy_and_cors(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.get("/mergecraft/static/hosted.js", headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code == 200
        assert "STUB" in response.text
        assert response.headers["content-type"].startswith("text/javascript")
        assert response.headers["content-security-policy"] == CSP + "; sandbox allow-scripts"
        assert response.headers["access-control-allow-origin"] == "*"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store"
        [call] = forwarded(harness.stub)
        assert call.path == "/hosted.js"
        assert call.method == "GET"
        assert "cookie" not in call.headers


def test_static_csp_has_exactly_one_sandbox_directive(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code == 200
        directives = [part.strip() for part in response.headers["content-security-policy"].split(";")]
        sandboxes = [part for part in directives if part.lower().startswith("sandbox")]
        assert sandboxes == ["sandbox allow-scripts"]


def test_an_upstream_sandbox_directive_is_overridden(tmp_path, monkeypatch):
    upstream = (
        "default-src 'none'; sandbox allow-scripts allow-same-origin; frame-ancestors http://localhost:8787"
    )
    with editor_app(tmp_path, monkeypatch, static_csp=upstream) as harness:
        response = harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code == 200
        csp = response.headers["content-security-policy"]
        directives = [part.strip() for part in csp.split(";")]
        assert [part for part in directives if part.lower().startswith("sandbox")] == [
            "sandbox allow-scripts"
        ]
        assert "allow-same-origin" not in csp
        assert "default-src 'none'" in csp
        assert "frame-ancestors http://localhost:8787" in csp


def test_static_without_upstream_csp_still_gets_the_sandbox(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, static_csp="") as harness:
        response = harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code == 200
        assert response.headers["content-security-policy"] == "sandbox allow-scripts"
        assert response.headers["access-control-allow-origin"] == "*"


def test_static_head_has_no_body(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.head(
            "/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN}
        )
        assert response.status_code == 200
        assert response.content == b""


@pytest.mark.parametrize(
    "path",
    [
        "/mergecraft/static/../secret",
        "/mergecraft/static/%2e%2e/secret",
        "/mergecraft/static/" + "a" * 201,
        "/mergecraft/static/a%5Cb",
    ],
)
def test_static_paths_outside_the_rule_are_refused(tmp_path, monkeypatch, path):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.get(path, headers={"Tailscale-User-Login": LOGIN})
        assert response.status_code in {404, 405}
        assert forwarded(harness.stub) == []


def test_static_is_read_only(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            "/mergecraft/static/hosted.js",
            headers={"Origin": BASE_URL, "Tailscale-User-Login": LOGIN},
        )
        assert response.status_code == 405
        assert forwarded(harness.stub) == []


def test_static_needs_no_session_but_still_checks_tailscale(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as harness:
        assert harness.http.get("/mergecraft/static/hosted.html").status_code == 200
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=LOGIN) as harness:
        denied = harness.http.get(
            "/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": "attacker"}
        )
        assert denied.status_code == 403
        assert harness.stub.requests == []


def test_the_dashboard_csp_is_unchanged_everywhere_but_the_static_proxy(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        headers = {"Tailscale-User-Login": LOGIN}
        for path in ("/", "/static/app.js", "/api/state", "/api/editor/v1"):
            assert harness.http.get(path, headers=headers).headers["content-security-policy"] == (
                DASHBOARD_CSP
            )
        refused = harness.http.get("/mergecraft/static/a%5Cb", headers=headers)
        assert refused.status_code == 404
        assert refused.headers["content-security-policy"] == DASHBOARD_CSP
        harness.stub.stop()
        unavailable = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert unavailable.status_code == 503
        assert unavailable.headers["content-security-policy"] == DASHBOARD_CSP


def test_with_the_add_on_off_every_route_is_404(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, mergecraft=False) as harness:
        headers = {"Tailscale-User-Login": LOGIN, "Origin": BASE_URL}
        assert harness.http.get("/api/editor/v1", headers=headers).status_code == 404
        assert harness.http.get("/api/editor/v1/compute/meta", headers=headers).status_code == 404
        assert (
            harness.http.post(
                "/api/editor/v1/compute/check", json={"configText": None}, headers=headers
            ).status_code
            == 404
        )
        assert harness.http.get("/mergecraft/static/hosted.html", headers=headers).status_code == 404
        assert harness.stub.requests == []


def test_a_stopped_editor_is_503_not_running_on_both_routes(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as harness:
        harness.stub.stop()
        compute = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert compute.status_code == 503
        assert compute.json()["code"] == "editor-unavailable"
        assert compute.json()["state"] == "not-running"
        static = harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN})
        assert static.status_code == 503
        assert static.json()["state"] == "not-running"


@pytest.mark.parametrize(
    ("stub_options", "state"),
    [({"serve_meta": False}, "image-too-old"), ({"contract": 9}, "contract-mismatch")],
)
def test_each_non_ready_state_refuses_both_routes(tmp_path, monkeypatch, stub_options, state):
    with editor_app(tmp_path, monkeypatch, **stub_options) as harness:
        compute = harness.http.post(
            "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
        )
        assert compute.status_code == 503
        assert compute.json()["state"] == state
        static = harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN})
        assert static.status_code == 503
        assert static.json()["state"] == state
        assert forwarded(harness.stub) == []


def test_the_token_never_reaches_a_log_or_a_response(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    with editor_app(tmp_path, monkeypatch) as harness:
        responses = [
            harness.http.get("/api/editor/v1", headers={"Tailscale-User-Login": LOGIN}),
            harness.http.get("/api/editor/v1/compute/meta", headers={"Tailscale-User-Login": LOGIN}),
            harness.http.post(
                "/api/editor/v1/compute/check", json={"configText": None}, headers=POST_HEADERS
            ),
            harness.http.get("/mergecraft/static/hosted.html", headers={"Tailscale-User-Login": LOGIN}),
        ]
        assert all(response.status_code == 200 for response in responses)
        for response in responses:
            assert token() not in response.text
            assert token() not in json.dumps(dict(response.headers))
        assert token() not in caplog.text
