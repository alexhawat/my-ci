"""Run directly with uv run python tests/test_audit_browser_boundaries.py for Chromium."""

import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urljoin

import pytest
import uvicorn
from editor_stub import EditorStub
from test_auth import auth_headers, login_session
from test_editor_proxy import LOGIN, editor_app, forwarded

from localci.app import create_app
from localci.auth_mailer import CapturingSignupMailer

STATIC = "/mergecraft/static/"


def test_editor_access(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as h:
        for method in ("GET", "HEAD"):
            assert h.http.request(method, STATIC + "hosted.js").status_code == 401
        assert not h.stub.requests
        login_session(h.http, h.controller)
        assert h.http.get(STATIC + "hosted.js").status_code == 200
        assert [call.path for call in forwarded(h.stub)] == ["/hosted.js"]


def test_editor_asset_paths(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch) as h:
        headers = {"Tailscale-User-Login": LOGIN}
        for path in (
            "api/hosted/meta",
            "api/hosted/meta.js",
            "a%2fb.js",
            "%68osted.js",
            "a//b.js",
            ".env.js",
            "foo..js",
        ):
            assert h.http.get(STATIC + path, headers=headers).status_code == 404
        assert not h.stub.requests
        assert h.http.get(STATIC + "hosted.html", headers=headers).status_code == 200


def test_nested_editor_asset_names():
    from localci.editor_proxy import _valid_static_path

    assert _valid_static_path("vendor/motion.mini.mjs")
    assert _valid_static_path("pages/hosted-pipeline.js")
    for path in [
        "x/" * 99 + "a.js",
        "dir.name/file.js",
        "a/.js",
        "a/..js",
        "hosted.html.js/other.js",
        "api/meta.js",
        "a.js/../b.css",
    ]:
        assert not _valid_static_path(path)


def test_frame_expiry_and_eviction(tmp_path):
    from localci.editor_proxy import EditorProxy

    now = 0
    proxy = EditorProxy(tmp_path, clock=lambda: now)

    def frame():
        return proxy.frame_redirect("fixture-session").headers["location"].removeprefix(STATIC)

    first = frame()
    assert proxy.frame_session_id(first) == "fixture-session"
    for _ in range(1023):
        frame()
    last = frame()
    assert proxy.frame_session_id(first) is None
    assert proxy.frame_session_id(last) == "fixture-session"
    now = 60
    assert proxy.frame_session_id(last) is None


def test_sandbox_assets_require_live_session(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as h:
        login_session(h.http, h.controller)
        frame = h.http.get(
            STATIC + "hosted.html", headers={"Sec-Fetch-Dest": "iframe"}, follow_redirects=False
        )
        assert frame.status_code == 307
        assert frame.headers["cache-control"] == "no-store"
        assert frame.headers["referrer-policy"] == "no-referrer"
        target = frame.headers["location"]
        asset = urljoin(target, "hosted.js")
        cookies = h.http.cookies
        h.http.cookies = {}
        assert h.http.get(asset).status_code == 200
        assert h.http.get(urljoin(target, "api/hosted/meta")).status_code == 401
        assert [call.path for call in forwarded(h.stub)] == ["/hosted.js"]
        h.http.cookies = cookies
        assert (
            h.http.post("/auth/logout", headers=auth_headers(h.http), follow_redirects=False).status_code
            == 303
        )
        assert h.http.get(asset).status_code == 401
        assert len(forwarded(h.stub)) == 1


@pytest.mark.parametrize("token", ["", "wrong"])
def test_logout_requires_csrf(tmp_path, monkeypatch, token):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as h:
        login_session(h.http, h.controller)
        headers = {"X-CSRF-Token": token} if token else {}
        assert h.http.post("/auth/logout", headers=headers, follow_redirects=False).status_code == 403
        foreign = {**auth_headers(h.http), "Origin": "https://other.example.com"}
        assert h.http.post("/auth/logout", headers=foreign, follow_redirects=False).status_code == 403
        assert h.http.get("/api/state").status_code == 200
        assert (
            h.http.post("/auth/logout", headers=auth_headers(h.http), follow_redirects=False).status_code
            == 303
        )
        assert h.http.get("/api/state").status_code == 401


def test_auth_pages_under_csp(tmp_path, monkeypatch):
    with editor_app(tmp_path, monkeypatch, auth=True, tailscale=None) as h:
        response = h.http.get("/auth/login")
        assert "style-src 'self'" in response.headers["content-security-policy"]
        assert "<style" not in response.text and " style=" not in response.text
        assert 'href="/static/auth.css"' in response.text
        assert h.http.get("/static/auth.css").status_code == 200


def browser_check(root: Path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        stub = EditorStub(root / "editor", frame_ancestor=origin).start()
        for key in list(os.environ):
            if key.startswith(("LOCALCI_", "MYCI_")):
                del os.environ[key]
        os.environ.update(
            LOCALCI_URL=origin,
            LOCALCI_EDITOR_DIR=str(stub.directory),
            MYCI_AUTH_ENABLED="1",
            MYCI_LOCAL_AUTH_ENABLED="1",
            MYCI_SESSION_SECRET="fixture-only-" + "x" * 32,
            MYCI_SIGNUP_ENABLED="1",
            MYCI_SIGNUP_ALLOWLIST="@example.com",
            MYCI_PUBLIC_BASE_URL="https://dashboard.example.com",
            MYCI_SMTP_HOST="smtp.example.com",
            MYCI_SMTP_FROM="fixture@example.com",
        )
        app = create_app(root / "data")
        app.state.auth.mailer = CapturingSignupMailer()
        app.state.controller.store.save_integrations({"mergecraft": True})
        app.state.auth.store.create_local_user("user@example.com", "fixture-only-password")
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            subprocess.run(
                [
                    "npm",
                    "--prefix",
                    "tests/browser",
                    "test",
                    "--",
                    "auth-logout.spec.cjs",
                    "--output",
                    str(root / "results"),
                ],
                env={**os.environ, "MYCI_BROWSER_FIXTURE": origin},
                check=True,
            )
        finally:
            server.should_exit = True
            thread.join(5)
            stub.stop()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        browser_check(Path(directory))
