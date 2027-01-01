"""Dashboard self-update: request lifecycle, drain gate, helper container and its outcome."""

import json
import os
import subprocess
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci import updater
from localci.app import create_app
from localci.store import Store

DIRECTORY = "/srv/my-ci"
RELEASE = {
    "repo": "example/project",
    "tag": "v1.2.3",
    "sha": "c" * 40,
    "dashboard": "sha256:" + "d" * 64,
    "executor": "sha256:" + "e" * 64,
}
CONFIRM = {**RELEASE, "from": "a" * 40}


@pytest.fixture(autouse=True)
def trusted_repository(monkeypatch):
    monkeypatch.setenv("LOCALCI_UPDATE_REPO", RELEASE["repo"])


def inspect(**labels):
    base = {
        "com.docker.compose.project": "myci",
        "com.docker.compose.project.working_dir": DIRECTORY,
        "com.docker.compose.project.config_files": f"{DIRECTORY}/compose.yaml",
    }
    return {
        "Image": "sha256:" + "1" * 64,
        "Config": {"Labels": {**base, **labels}},
        "Mounts": [{"Source": "/run/docker.sock", "Destination": "/var/run/docker.sock"}],
    }


def test_deployment_comes_from_the_worker_compose_labels(monkeypatch):
    monkeypatch.delenv("LOCALCI_SELF_UPDATE", raising=False)
    target, reason = updater.deployment(inspect())
    assert reason == ""
    assert target == {
        "project": "myci",
        "directory": DIRECTORY,
        "files": [f"{DIRECTORY}/compose.yaml"],
        "image": "sha256:" + "1" * 64,
        "socket": "/run/docker.sock",
    }
    assert updater.deployment({"Config": {"Labels": {}}})[0] is None
    files = [f"{DIRECTORY}/compose.yaml", f"{DIRECTORY}/compose.lightweight.yaml"]
    overlay = inspect(**{"com.docker.compose.project.config_files": ",".join(files)})
    assert updater.deployment(overlay)[0]["files"] == files
    custom = inspect(**{"com.docker.compose.project.config_files": f"{files[0]},{DIRECTORY}/custom.yaml"})
    assert "standard compose.yaml" in updater.deployment(custom)[1]
    outside = inspect(**{"com.docker.compose.project.config_files": "/etc/compose.yaml"})
    assert "inside the project directory" in updater.deployment(outside)[1]
    assert "socket" in updater.deployment({**inspect(), "Mounts": []})[1]
    monkeypatch.setenv("LOCALCI_SELF_UPDATE", "0")
    assert "turned off" in updater.deployment(inspect())[1]


def test_helper_runs_outside_the_compose_project_with_the_checkout_at_its_host_path():
    target, _ = updater.deployment(inspect())
    args = updater.helper_command(target, "myci-update-1", RELEASE, "a" * 40)
    assert args[:6] == ["docker", "run", "-d", "--name", "myci-update-1", "--label"]
    assert not any(a.startswith("com.docker.compose") for a in args)
    assert f"{DIRECTORY}:{DIRECTORY}" in args and "/run/docker.sock:/var/run/docker.sock" in args
    env = dict(a.split("=", 1) for a, flag in zip(args[1:], args[:-1], strict=True) if flag == "-e")
    assert env["LOCALCI_COMPOSE"] == (
        f"docker compose --project-name myci --project-directory {DIRECTORY} -f {DIRECTORY}/compose.yaml"
    )
    assert env["LOCALCI_RUNNING_VERSION"] == "a" * 40 and json.loads(env["LOCALCI_RELEASE"]) == RELEASE
    assert args[-5:] == ["--entrypoint", "python", target["image"], "-I", "/app/localci/updater.py"]


def test_a_pending_or_running_update_stops_new_runs():
    settings = {"paused": False}
    assert updater.admits_runs(settings, {})
    assert updater.admits_runs(settings, {"state": "failed"})
    assert not updater.admits_runs(settings, {"state": "requested"})
    assert not updater.admits_runs(settings, {"state": "running"})
    assert not updater.admits_runs({"paused": True}, {})


def test_transition_only_from_allowed_states(tmp_path):
    store = Store(tmp_path / "localci.db")
    assert updater.transition(store, (None,), {"state": "requested"})
    assert not updater.transition(store, (None, "failed"), {"state": "requested"})
    assert updater.transition(store, ("requested",), {"state": "cancelled"})
    assert updater.load(store) == {"state": "cancelled"}


async def test_start_records_the_helper_or_why_it_could_not_start(tmp_path, monkeypatch):
    store = Store(tmp_path / "localci.db")
    calls = []

    async def docker(*args, max_seconds):
        assert max_seconds == 15
        calls.append(args)
        return 0, "container-id\n"

    monkeypatch.setattr(updater, "docker", docker)
    await updater.start(store, None, "not compose")
    assert updater.load(store) == {}  # Nothing was requested.
    updater.save(store, {"state": "requested", "requested": 1.0})
    await updater.start(store, None, "Self-update needs Compose.")
    assert updater.load(store)["state"] == "failed"
    assert updater.load(store)["error"] == "Self-update needs Compose."
    assert not calls
    updater.save(store, {"state": "requested", "requested": 1.0})
    await updater.start(store, updater.deployment(inspect())[0], "")
    assert updater.load(store)["state"] == "failed" and not calls
    updater.save(store, {"state": "requested", "from": "b" * 40, "release": RELEASE})
    monkeypatch.setenv("LOCALCI_VERSION", "b" * 40)
    await updater.start(store, updater.deployment(inspect())[0], "")
    state = updater.load(store)
    assert state["state"] == "running" and state["from"] == "b" * 40
    assert calls[0][:4] == ("run", "-d", "--name", state["helper"])


@pytest.mark.parametrize("status", ["created", "exited"])
async def test_timed_out_launch_cannot_report_success_without_start(tmp_path, monkeypatch, status):
    store = Store(tmp_path / "localci.db")
    monkeypatch.setenv("LOCALCI_VERSION", "b" * 40)
    updater.save(store, {"state": "requested", "from": "b" * 40, "release": RELEASE})
    removals = []

    async def docker(*args, max_seconds=None):
        if args[0] == "run":
            assert max_seconds == 15
            return 124, "Docker command timed out"
        if args[0] == "inspect":
            return 0, json.dumps(
                {"Running": False, "Status": status, "StartedAt": "0001-01-01T00:00:00Z", "ExitCode": 0}
            )
        assert args == ("rm", running["helper"])
        removals.append(args)
        return (1, "container is running") if len(removals) == 1 else (0, "")

    monkeypatch.setattr(updater, "docker", docker)
    await updater.start(store, updater.deployment(inspect())[0], "")
    running = updater.load(store)
    assert running["state"] == "running"
    await updater.reconcile(store)
    assert updater.load(store) == running
    await updater.reconcile(store)
    result = updater.load(store)
    assert result["state"] == "failed" and "to" not in result
    assert "did not start" in result["error"]
    store.close()


async def test_reconcile_records_the_helper_outcome_and_removes_it(tmp_path, monkeypatch):
    store = Store(tmp_path / "localci.db")
    results = {}
    removed = []

    async def docker(*args):
        if args[0] == "inspect":
            return results["inspect"]
        if args[0] == "logs":
            return 0, results["log"]
        removed.append(args)
        return 0, ""

    monkeypatch.setattr(updater, "docker", docker)
    running = {"state": "running", "helper": "myci-update-1", "started": time.time()}
    updater.save(store, running)
    results["inspect"] = (0, json.dumps({"Running": True}))
    await updater.reconcile(store)
    assert updater.load(store) == running and not removed

    results.update(
        inspect=(
            0,
            json.dumps(
                {"Status": "exited", "StartedAt": "2026-01-01T00:00:00Z", "Running": False, "ExitCode": 0}
            ),
        ),
        log=f"localci-update: {'a' * 40} {'c' * 40}\nUpdated to {'c' * 40}.\n",
    )
    await updater.reconcile(store)
    state = updater.load(store)
    assert state["state"] == "succeeded" and state["to"] == "c" * 40 and "Updated to" in state["log"]
    assert removed == [("rm", "-f", "myci-update-1")]

    updater.save(store, running)
    results.update(
        inspect=(
            0,
            json.dumps(
                {"Status": "exited", "StartedAt": "2026-01-01T00:00:00Z", "Running": False, "ExitCode": 3}
            ),
        ),
        log="The deployment checkout has uncommitted changes to tracked files.\n",
    )
    await updater.reconcile(store)
    assert updater.load(store)["state"] == "failed"
    assert updater.load(store)["error"].startswith("The deployment checkout has uncommitted")

    updater.save(store, running)
    results["inspect"] = (1, "No such object")
    await updater.reconcile(store)
    assert updater.load(store)["error"] == "The update helper disappeared."


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    monkeypatch.setenv("LOCALCI_VERSION", "a" * 40)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.github.request = AsyncMock(
        return_value={
            "tag_name": "v1.2.3",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-11-20T10:00:00Z",
            "body": f"- ghcr.io/example/project/dashboard@{RELEASE['dashboard']}\n- ghcr.io/example/project/executor@{RELEASE['executor']}\nSource commit {RELEASE['sha']}",
        }
    )
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        yield http, controller


def worker_online(controller, unavailable=""):
    controller.store.execute(
        "INSERT INTO settings VALUES('worker_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (
            json.dumps(
                {
                    "heartbeat": time.time(),
                    "version": "a" * 40,
                    "update_unavailable": unavailable,
                    "update_protocol": updater.PROTOCOL,
                }
            ),
        ),
    )


def test_update_api_reports_versions_and_guards_the_request(client):
    http, controller = client
    data = http.get("/api/update").json()
    assert data["current"] == "a" * 40
    assert data["latest"]["sha"] == "c" * 40 and data["latest"]["tag"] == "v1.2.3"
    assert data["latest"]["repo"] == "example/project"
    assert data["unavailable"] == "The execution worker is offline."
    assert http.post("/api/update").status_code == 400

    worker_online(controller, "Self-update needs my-ci to run under Docker Compose from a git checkout.")
    assert "Docker Compose" in http.post("/api/update").json()["detail"]

    worker_online(controller)
    assert http.post("/api/update").status_code == 400
    for field in CONFIRM:
        assert http.post("/api/update", json={**CONFIRM, field: "f" * 40}).status_code == 409
    response = http.post("/api/update", json=CONFIRM)
    assert response.status_code == 200
    state = response.json()["update"]
    assert state["state"] == "requested" and state["requested_by"] == "owner@example.com"
    assert state["from"] == "a" * 40
    assert state["release"] == RELEASE
    assert http.post("/api/update", json=CONFIRM).status_code == 409
    assert http.delete("/api/update").json()["update"]["state"] == "cancelled"
    assert http.delete("/api/update").status_code == 409
    assert http.post("/api/update", headers={"Origin": "https://evil.test"}).status_code == 403
    calls = controller.github.request.await_count
    http.get("/api/update")
    assert controller.github.request.await_count == calls


def _fake_compose(path):
    path.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$COMPOSE_LOG"\n'
        'case "$*" in\n'
        '  *"--state --require-addon") exit "${ADDON_EXIT:-0}" ;;\n'
        '  *"--profile mergecraft up"*) exit "${EDITOR_EXIT:-0}" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    path.chmod(0o755)
    return path


def _run_editor_block(tmp_path, *, addon_exit: int, editor_exit: int):
    compose = _fake_compose(tmp_path / "compose")
    log = tmp_path / "compose.log"
    env = {
        **os.environ,
        "LOCALCI_COMPOSE": str(compose),
        "COMPOSE_LOG": str(log),
        "ADDON_EXIT": str(addon_exit),
        "EDITOR_EXIT": str(editor_exit),
    }
    result = subprocess.run(["sh", "-c", updater.EDITOR_BLOCK], env=env, capture_output=True, text=True)
    return result, log.read_text() if log.exists() else ""


def test_the_editor_block_starts_the_editor_when_the_add_on_is_on(tmp_path):
    result, log = _run_editor_block(tmp_path, addon_exit=0, editor_exit=0)
    assert result.returncode == 0
    assert "exec -T app python -m localci.editor_proxy --state --require-addon" in log
    assert "--profile mergecraft up -d --no-build editor" in log


def test_the_editor_block_does_nothing_when_the_add_on_is_off(tmp_path):
    result, log = _run_editor_block(tmp_path, addon_exit=3, editor_exit=0)
    assert result.returncode == 0
    assert "localci.editor_proxy --state --require-addon" in log
    assert "--profile mergecraft up" not in log
    assert result.stderr == ""


def test_a_failed_state_question_prints_the_hint_and_starts_nothing(tmp_path):
    result, log = _run_editor_block(tmp_path, addon_exit=1, editor_exit=0)
    assert result.returncode == 0
    assert "localci.editor_proxy --state --require-addon" in log
    assert "--profile mergecraft up" not in log
    assert "docker compose --profile mergecraft up -d editor" in result.stderr


def test_a_failure_to_start_the_editor_does_not_fail_the_update(tmp_path):
    result, log = _run_editor_block(tmp_path, addon_exit=0, editor_exit=1)
    assert result.returncode == 0
    assert "--profile mergecraft up -d --no-build editor" in log
    assert "editor" in (result.stderr + result.stdout).lower()


def test_moved_release_requires_a_new_confirmation(client):
    http, controller = client
    worker_online(controller)
    assert http.get("/api/update").json()["latest"]["sha"] == CONFIRM["sha"]
    data = controller.github.request.return_value
    data["body"] = data["body"].replace(CONFIRM["sha"], "b" * 40)
    assert http.post("/api/update", json=CONFIRM).status_code == 409
    assert updater.load(controller.store) == {}
    controller.github.request.assert_awaited_with("GET", "repos/example/project/releases/latest")


def test_a_branch_candidate_is_exact_and_limited_to_offered_branches():
    branch = {"repo": RELEASE["repo"], "branch": "test", "sha": "c" * 40}
    updater.validate(branch)
    for bad in (
        {"branch": "feature"},
        {"branch": None},
        {"repo": "example/other"},
        {"sha": "c" * 7},
        {"tag": "v1.2.3"},
    ):
        with pytest.raises(ValueError):
            updater.validate({**branch, **bad})


@pytest.mark.parametrize("tag,valid", [("v0.0.1a", True), ("v1.2.3rc1", True), ("v0.0.1x", False)])
def test_pre_release_tags(tag, valid):
    if valid:
        updater.validate({**RELEASE, "tag": tag})
    else:
        with pytest.raises(ValueError):
            updater.validate({**RELEASE, "tag": tag})


def test_update_from_a_branch_confirms_its_latest_commit(client):
    http, controller = client
    worker_online(controller)
    tips = {"main": "a" * 40, "test": "b" * 40}

    async def request(method, path):
        sha = tips[path.removeprefix("repos/example/project/commits/")]
        return {"sha": sha, "commit": {"committer": {"date": "2026-11-20T10:00:00Z"}}}

    controller.github.request = AsyncMock(side_effect=request)
    latest = http.get("/api/update?branch=test").json()["latest"]
    assert latest["branch"] == "test" and latest["sha"] == tips["test"] and "tag" not in latest
    # Sources are cached separately.
    assert http.get("/api/update?branch=main").json()["latest"]["sha"] == tips["main"]
    assert http.get("/api/update?branch=test").json()["latest"]["sha"] == tips["test"]
    assert controller.github.request.await_count == 2
    assert http.get("/api/update?branch=feature").status_code == 422

    confirm = {"repo": "example/project", "branch": "test", "sha": tips["test"], "from": "a" * 40}
    assert http.post("/api/update", json={**confirm, "branch": "feature"}).status_code == 400
    assert http.post("/api/update", json={**confirm, "branch": ["test"]}).status_code == 400
    assert http.post("/api/update", json={**confirm, "sha": "f" * 40}).status_code == 409
    # The running revision is already the tip of main.
    assert (
        http.post("/api/update", json={**confirm, "branch": "main", "sha": tips["main"]}).status_code == 409
    )
    tips["test"] = "d" * 40
    assert http.post("/api/update", json=confirm).status_code == 409
    confirm["sha"] = tips["test"]
    state = http.post("/api/update", json=confirm).json()["update"]
    assert state["state"] == "requested"
    assert state["release"] == {"repo": "example/project", "branch": "test", "sha": tips["test"]}


def test_an_unreadable_branch_offers_no_update(client):
    http, controller = client
    worker_online(controller)
    controller.github.request = AsyncMock(side_effect=RuntimeError("HTTP 404"))
    assert "test branch" in http.get("/api/update?branch=test").json()["latest"]["error"]
