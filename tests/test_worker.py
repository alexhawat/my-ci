"""Lifecycle boundaries: dashboard restarts must never touch active execution."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci.app import Controller, create_app
from localci.worker import healthy, serve, worker_lock
from tests.test_service import pr, repo


def test_dashboard_restart_preserves_active_run_and_durable_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner")
    monkeypatch.setenv("LOCALCI_URL", "https://localci.test")
    observer = Controller(tmp_path)
    observer.store.discover([repo()])
    rid = observer.store.enqueue("owner/repo", pr(), {"review": True})
    observer.store.claim()
    monitor, worker = AsyncMock(), AsyncMock()
    monkeypatch.setattr(Controller, "monitor", monitor)
    monkeypatch.setattr(Controller, "worker", worker)
    for _ in range(2):
        with TestClient(create_app(tmp_path)) as client:
            response = client.post(
                "/api/sync", headers={"Tailscale-User-Login": "owner", "Origin": "https://localci.test"}
            )
            assert response.status_code == 200
            assert client.get("/healthz").status_code == 200
        assert observer.store.rows("SELECT state,cancel FROM runs WHERE id=?", (rid,)) == [
            {"state": "running", "cancel": 0}
        ]
    monitor.assert_not_called()
    worker.assert_not_called()
    assert {r["key"] for r in observer.store.rows("SELECT key FROM settings WHERE key LIKE 'worker_%'")} == {
        "worker_sync",
        "worker_wake",
    }
    observer.store.close()


def test_worker_exclusive_lock_released_after_owner_exits(tmp_path):
    with worker_lock(tmp_path):
        with pytest.raises(RuntimeError, match="already owns"):
            with worker_lock(tmp_path):
                pytest.fail("Second worker acquired ownership")
    with worker_lock(tmp_path):
        pass


async def test_worker_receives_dashboard_sync_and_publishes_status(tmp_path):
    worker = Controller(tmp_path)
    dashboard = Controller(tmp_path)
    worker.login = "owner"
    worker.capacity = {"cpus": 32, "memory_gb": 125}
    worker.last_discovery = 123
    dashboard.notify(discover=True)
    task = asyncio.create_task(worker.heartbeat())
    try:
        for _ in range(100):
            if dashboard.status()["online"]:
                break
            await asyncio.sleep(0.01)
        status = dashboard.status()
        assert status["online"] and status["login"] == "owner"
        assert status["capacity"] == worker.capacity
        assert worker.last_discovery == 0 and worker.wake.is_set()
        assert healthy(tmp_path)
        worker.store.execute(
            "UPDATE settings SET value=? WHERE key='worker_status'", (json.dumps({**status, "heartbeat": 1}),)
        )
        assert not dashboard.status()["online"] and not healthy(tmp_path)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        dashboard.store.close()
        worker.store.close()


async def test_worker_supervision_stops_and_releases_ownership(tmp_path, monkeypatch):
    running = asyncio.Event()
    stopped = asyncio.Event()

    async def execution(self):
        running.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Controller, "worker", execution)
    monkeypatch.setattr(Controller, "monitor", execution)
    task = asyncio.create_task(serve(tmp_path, stopped))
    await asyncio.wait_for(running.wait(), 2)
    stopped.set()
    await asyncio.wait_for(task, 2)
    assert not healthy(tmp_path)
    with worker_lock(tmp_path):
        pass


def test_worker_module_retains_lifecycle_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_DATA", str(tmp_path))
    # Run the worker as __main__ so the test exercises the actual launcher.
    # The subprocess isolates signal hooks and logging handlers from pytest.
    launcher = """
import asyncio
import os
import runpy
import signal

from localci.controller import Controller


async def idle(self):
    await asyncio.Event().wait()


async def stop_worker(self):
    os.kill(os.getpid(), signal.SIGTERM)
    await idle(self)


Controller.monitor = idle
Controller.worker = stop_worker
runpy.run_module("localci.worker", run_name="__main__", alter_sys=True)
"""
    subprocess.run([sys.executable, "-c", launcher], check=True, timeout=10)
    retained = (tmp_path / "service-logs" / "worker.log").read_text()
    assert "Execution worker starting" in retained
    assert "Execution worker stopped" in retained


def test_web_cannot_enable_legacy_execution(tmp_path):
    with pytest.raises(ValueError, match="separate service"):
        create_app(tmp_path, background=True)


def test_dashboard_compose_has_no_docker_access():
    import yaml

    services = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    assert all(
        "docker.sock" not in value and "runner-image.tar" not in value for value in services["app"]["volumes"]
    )
    assert any("docker.sock" in value for value in services["worker"]["volumes"])
    assert "ports" not in services["worker"] and "depends_on" not in services["worker"]
    assert services["worker"]["image"] != services["app"]["image"]


async def test_execution_finishes_across_dashboard_restarts(tmp_path, monkeypatch):
    """Real scheduler/shared queue, bounded fake work; no Docker or provider request."""
    started, release, finished, shutdown = (asyncio.Event() for _ in range(4))

    async def scheduler(self):
        self.capacity = {"cpus": 32, "memory_gb": 125}
        await self.schedule()

    async def execute(self, run):
        started.set()
        await release.wait()
        self.store.finish(run["id"], "success", "Completed independently of dashboard")
        finished.set()

    async def monitor(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(Controller, "worker", scheduler)
    monkeypatch.setattr(Controller, "execute_run", execute)
    monkeypatch.setattr(Controller, "monitor", monitor)
    owner = Controller(tmp_path)
    rid = owner.store.enqueue("owner/repo", pr(), {"review": False})
    task = asyncio.create_task(serve(tmp_path, shutdown))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(2):
            with TestClient(create_app(tmp_path)) as client:
                assert client.get("/healthz").status_code == 200
            assert not task.done()
            assert owner.store.rows("SELECT state FROM runs WHERE id=?", (rid,))[0]["state"] == "running"
        # No dashboard is running when execution completes.
        release.set()
        await asyncio.wait_for(finished.wait(), 3)
        assert owner.store.rows("SELECT state FROM runs WHERE id=?", (rid,))[0]["state"] == "success"
    finally:
        shutdown.set()
        await asyncio.wait_for(task, 3)
        owner.store.close()


# ---------------------------------------- the review image label (plan 0005, W1.2, D7)

CONTRACT_LABEL = "org.my-ci.editor-contract"


class _FakeProcess:
    """The parts of ``asyncio.subprocess.Process`` the worker uses, over fixed output."""

    def __init__(self, output: bytes):
        self._output = output
        self.returncode = 0

    async def communicate(self):
        return self._output, b""

    async def wait(self):
        return self.returncode


def _inspect_output(args, image: dict) -> bytes:
    """Answer ``docker image inspect`` for the format the worker asks for."""

    def formatted(flag: str) -> str:
        return str(args[args.index(flag) + 1]) if flag in args else ""

    template = formatted("--format") or formatted("-f")
    labels = {CONTRACT_LABEL: image["label"]}
    document = [{"Id": image["id"], "Config": {"Labels": labels}}]
    if "json" in template or not template:
        return json.dumps(document).encode()
    if ".Id" in template and "Labels" in template:
        return f"{image['id']} {image['label']}".encode()
    if "Labels" in template:
        return str(image["label"]).encode()
    return image["id"].encode()


@pytest.mark.xfail(
    reason="green after W3: the heartbeat reports the review image editor contract label",
    strict=False,
)
async def test_the_heartbeat_reports_the_review_image_contract_label(tmp_path, monkeypatch):
    """D7: the worker reads the label and reports it; the image id change refreshes it."""
    image = {"id": "sha256:" + "1" * 64, "label": "1"}
    calls: list[tuple] = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        output = b""
        if args and args[0] == "docker" and "inspect" in args:
            output = _inspect_output(args, image)
        return _FakeProcess(output)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("LOCALCI_REVIEW_IMAGE", "localci-review:1")
    worker = Controller(tmp_path)
    dashboard = Controller(tmp_path)
    task = asyncio.create_task(worker.heartbeat())

    async def wait_for_image(image_id: str) -> dict:
        for _ in range(500):
            status = dashboard.status()
            if status.get("review_image", {}).get("id") == image_id:
                return status
            await asyncio.sleep(0.01)
        raise AssertionError(f"worker_status never reported image {image_id}")

    try:
        status = await wait_for_image(image["id"])
        assert status["review_image"]["editor_contract"] == "1"

        image.update(id="sha256:" + "2" * 64, label="2")
        status = await wait_for_image(image["id"])
        assert status["review_image"]["editor_contract"] == "2"
        inspected = [args for args in calls if args and args[0] == "docker" and "inspect" in args]
        assert len(inspected) >= 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        dashboard.store.close()
        worker.store.close()
