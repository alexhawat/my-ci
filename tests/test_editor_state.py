"""The four editor states and the state command (plan 0003, W1.3; spec §5.3, D10-D12)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from editor_stub import EditorStub, short_directory, stale_socket

DETAIL_MISSING = "The editor socket is not there"
DETAIL_REFUSED = "The editor socket refused the connection"
DETAIL_OLD_IMAGE = "The review image has no hosted editor"
DETAIL_TIMEOUT = "The editor did not answer"
DETAIL_TOKEN = "The editor token is missing or invalid"


class Clock:
    """An injected clock for the 5 s state cache."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def proxy(directory: Path, clock: Clock, **kwargs):
    from localci.editor_proxy import EditorProxy

    return EditorProxy(directory, clock=clock, **kwargs)


async def test_ready_reports_contract_one(tmp_path):
    clock = Clock()
    with EditorStub(tmp_path) as stub:
        state = await proxy(stub.directory, clock).state()
    assert state == {"state": "ready", "detail": "", "contract": 1}
    assert stub.calls("/api/hosted/meta")[0].headers["authorization"] == "Bearer hosted-stub-token"


async def test_missing_socket_is_not_running(tmp_path):
    state = await proxy(tmp_path, Clock()).state()
    assert state["state"] == "not-running"
    assert state["detail"] == DETAIL_MISSING
    assert state["contract"] is None


async def test_refusing_socket_is_not_running(tmp_path):
    directory = short_directory()
    try:
        stale_socket(directory)
        state = await proxy(directory, Clock()).state()
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    assert state["state"] == "not-running"
    assert state["detail"] == DETAIL_REFUSED


async def test_meta_404_is_image_too_old(tmp_path):
    with EditorStub(tmp_path, serve_meta=False) as stub:
        state = await proxy(stub.directory, Clock()).state()
    assert state["state"] == "image-too-old"
    assert state["detail"] == DETAIL_OLD_IMAGE


async def test_another_contract_is_contract_mismatch(tmp_path):
    with EditorStub(tmp_path, contract=7) as stub:
        state = await proxy(stub.directory, Clock()).state()
    assert state["state"] == "contract-mismatch"
    assert state["contract"] == 7
    assert "1" in state["detail"] and "7" in state["detail"]


async def test_wrong_token_is_not_running_after_one_reread(tmp_path):
    with EditorStub(tmp_path, wrong_token=True) as stub:
        state = await proxy(stub.directory, Clock()).state()
    assert state["state"] == "not-running"
    assert "401" in state["detail"]
    # The first answer, then exactly one re-read of the token and one retry.
    assert len(stub.calls("/api/hosted/meta")) == 2


async def test_slow_meta_is_not_running(tmp_path):
    with EditorStub(tmp_path, slow_seconds=0.5) as stub:
        state = await proxy(stub.directory, Clock(), timeout=0.05).state()
    assert state["state"] == "not-running"
    assert state["detail"] == DETAIL_TIMEOUT
    assert len(stub.calls("/api/hosted/meta")) == 1


async def test_another_answer_is_not_running(tmp_path):
    with EditorStub(tmp_path, meta_status=500) as stub:
        state = await proxy(stub.directory, Clock()).state()
    assert state["state"] == "not-running"
    assert "500" in state["detail"]


async def test_the_state_is_cached_for_five_seconds(tmp_path):
    clock = Clock()
    with EditorStub(tmp_path) as stub:
        editor = proxy(stub.directory, clock)
        assert (await editor.state())["state"] == "ready"
        assert (await editor.state())["state"] == "ready"
        assert len(stub.calls("/api/hosted/meta")) == 1
        clock.advance(5.1)
        assert (await editor.state())["state"] == "ready"
        assert len(stub.calls("/api/hosted/meta")) == 2


async def test_a_restarted_editor_is_picked_up_with_its_new_token(tmp_path):
    clock = Clock()
    with EditorStub(tmp_path) as stub:
        editor = proxy(stub.directory, clock)
        assert (await editor.state())["state"] == "ready"
        stub.restart(token="second-token")
        clock.advance(5.1)
        assert (await editor.state())["state"] == "ready"
        assert stub.calls("/api/hosted/meta")[-1].headers["authorization"] == "Bearer second-token"


@pytest.mark.parametrize("token", ["", "x" * 201])
async def test_an_empty_or_overlong_token_is_refused(tmp_path, token):
    clock = Clock()
    with EditorStub(tmp_path) as stub:
        editor = proxy(stub.directory, clock)
        assert (await editor.state())["state"] == "ready"
        stub.token_path.write_text(token)
        clock.advance(5.1)
        state = await editor.state()
    assert state["state"] == "not-running"
    assert state["detail"] == DETAIL_TOKEN
    # The invalid token itself is never sent; one unauthenticated probe tells a live
    # socket apart from a stale one.
    assert all(not call.headers.get("authorization") for call in stub.calls("/api/hosted/meta")[1:])


def test_the_editor_api_reports_the_state(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localci.app import create_app

    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    with EditorStub(tmp_path / "editor") as stub:
        monkeypatch.setenv("LOCALCI_EDITOR_DIR", str(stub.directory))
        app = create_app(tmp_path / "data")
        app.state.controller.store.save_integrations({"mergecraft": True, "agent_access": False})
        response = TestClient(app).get(
            "/api/editor/v1", headers={"tailscale-user-login": "owner@example.com"}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["contract"] == 1
    assert body["editor"]["state"] == "ready"
    assert body["editor"]["contract"] == 1


def _state_command(tmp_path, monkeypatch, *args, mergecraft=True, editor_directory=None, seed=True):
    from localci.store import Store

    data = tmp_path / "data"
    if seed:
        store = Store(data / "localci.db")
        store.save_integrations({"mergecraft": mergecraft, "agent_access": False})
        store.close()
    env = {
        **os.environ,
        "LOCALCI_DATA": str(data),
        "LOCALCI_EDITOR_DIR": str(editor_directory or tmp_path / "editor"),
    }
    return subprocess.run(
        [sys.executable, "-m", "localci.editor_proxy", "--state", *args],
        env=env,
        capture_output=True,
        text=True,
    )


def test_the_state_command_prints_one_json_line(tmp_path, monkeypatch):
    with EditorStub(tmp_path / "editor") as stub:
        result = _state_command(tmp_path, monkeypatch, editor_directory=stub.directory)
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {"addon", "state", "detail"}
    assert payload["addon"] is True and payload["state"] == "ready"


def test_require_addon_exits_three_when_the_add_on_is_off(tmp_path, monkeypatch):
    result = _state_command(tmp_path, monkeypatch, "--require-addon", mergecraft=False)
    assert result.returncode == 3
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["addon"] is False


def test_require_addon_exits_zero_when_the_add_on_is_on(tmp_path, monkeypatch):
    with EditorStub(tmp_path / "editor") as stub:
        result = _state_command(tmp_path, monkeypatch, "--require-addon", editor_directory=stub.directory)
    assert result.returncode == 0, result.stderr


def test_the_state_command_reads_the_database_without_migrating(tmp_path, monkeypatch):
    from localci.store import Store

    data = tmp_path / "data"
    database = data / "localci.db"
    store = Store(database)
    store.save_integrations({"mergecraft": True, "agent_access": False})
    store.close()
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA user_version=12")
        connection.commit()
    os.chmod(database, 0o444)
    try:
        with EditorStub(tmp_path / "editor") as stub:
            result = _state_command(tmp_path, monkeypatch, editor_directory=stub.directory, seed=False)
    finally:
        os.chmod(database, 0o644)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["addon"] is True and payload["state"] == "ready"
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 12
