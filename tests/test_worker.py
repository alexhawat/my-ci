"""Lifecycle boundaries: dashboard restarts must never touch active execution."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci import controller as controller_module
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
    """The parts of ``asyncio.subprocess.Process`` the worker uses, over fixed output.

    ``returncode`` models a failed ``docker``; ``hang`` models one whose output pipe never
    closes, so ``communicate()`` (and an unkilled ``wait()``) block until the event is set.
    ``kill()`` releases both, like the real process a timeout path reaps (MC-327ce2).
    """

    def __init__(self, output: bytes = b"", *, returncode: int = 0, hang: asyncio.Event | None = None):
        self._output = output
        self._hang = hang
        self.returncode = returncode
        self.killed = False

    async def communicate(self):
        if self._hang is not None:
            await self._hang.wait()
        return self._output, b""

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        if self._hang is not None and not self.killed:
            await self._hang.wait()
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


async def _status_until(dashboard: Controller, reached, *, attempts: int = 800) -> dict:
    """Poll the dashboard's view until ``reached(status)``; callers bound this with wait_for."""
    for _ in range(attempts):
        status = dashboard.status()
        if reached(status):
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("worker_status never reached the expected state")


async def test_a_hung_review_image_probe_does_not_stall_the_heartbeat(tmp_path, monkeypatch):
    """MC-327ce2: a wedged ``docker image inspect`` must time out, not stop the heartbeat.

    The heartbeat runs every two seconds with no other deadline; without a timeout around the
    probe a single stuck pipe means the ``worker_status`` write never happens and the worker
    looks dead. The fake process blocks ``communicate()`` forever, and only ``kill()`` releases
    ``wait()``, so the pass can finish only by reaping the probe it gave up on.
    """
    image = {"id": "sha256:" + "3" * 64, "label": "1"}
    hang = asyncio.Event()
    hung: list[_FakeProcess] = []
    probes = 0

    async def fake_exec(*args, **kwargs):
        nonlocal probes
        if args and args[0] == "docker" and "inspect" in args:
            probes += 1
            if probes == 1:
                return _FakeProcess(_inspect_output(args, image))
            process = _FakeProcess(hang=hang)
            hung.append(process)
            return process
        return _FakeProcess(b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    # The fix introduces the constant. On the current code it is unused, so the second pass
    # hangs and the bounded waits below are what fail the test instead of the suite.
    monkeypatch.setattr(controller_module, "REVIEW_IMAGE_TIMEOUT", 0.05, raising=False)
    monkeypatch.setenv("LOCALCI_REVIEW_IMAGE", "localci-review:1")
    worker = Controller(tmp_path)
    dashboard = Controller(tmp_path)
    task = asyncio.create_task(worker.heartbeat())
    try:
        first = await asyncio.wait_for(
            _status_until(dashboard, lambda status: status.get("review_image", {}).get("id") == image["id"]),
            5,
        )
        assert first["review_image"] == {"id": image["id"], "editor_contract": "1"}

        # The next pass finds the image inspect wedged; the heartbeat must still write a record
        # and keep the image it last read rather than nulling a field the tab depends on.
        later = await asyncio.wait_for(
            _status_until(dashboard, lambda status: status["heartbeat"] > first["heartbeat"]),
            8,
        )
        assert later["review_image"] == first["review_image"]
        assert hung, "the second heartbeat pass never reached the wedged image inspect"
        assert all(process.killed for process in hung), "the timed-out inspect was left running"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        dashboard.store.close()
        worker.store.close()


@pytest.mark.parametrize("failure", ["nonzero-exit", "oserror"])
async def test_a_failed_review_image_probe_keeps_the_last_label(tmp_path, monkeypatch, failure):
    """MC-7e973e: a transient Docker failure must not erase the last inspected image.

    ``read_review_image()`` answers ``None`` for "could not read"; the heartbeat must not
    overwrite the record it already knows with that ``None``, or one hiccup makes the tab say
    ``image-too-old`` until the next successful pass.
    """
    image = {"id": "sha256:" + "4" * 64, "label": "1"}
    inspected = 0

    async def fake_exec(*args, **kwargs):
        nonlocal inspected
        if not (args and args[0] == "docker" and "inspect" in args):
            return _FakeProcess(b"")
        inspected += 1
        if inspected == 1:
            return _FakeProcess(_inspect_output(args, image))
        if failure == "oserror":
            raise FileNotFoundError(2, "No such file or directory", "docker")
        return _FakeProcess(returncode=125)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("LOCALCI_REVIEW_IMAGE", "localci-review:1")
    worker = Controller(tmp_path)
    dashboard = Controller(tmp_path)
    task = asyncio.create_task(worker.heartbeat())
    try:
        first = await asyncio.wait_for(
            _status_until(dashboard, lambda status: status.get("review_image", {}).get("id") == image["id"]),
            5,
        )
        assert first["review_image"] == {"id": image["id"], "editor_contract": "1"}

        later = await asyncio.wait_for(
            _status_until(dashboard, lambda status: status["heartbeat"] > first["heartbeat"]),
            8,
        )
        assert inspected >= 2, f"the second pass never repeated the probe ({failure})"
        assert later["review_image"] == {"id": image["id"], "editor_contract": "1"}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        dashboard.store.close()
        worker.store.close()


async def test_a_first_failed_review_image_probe_reports_no_image(tmp_path, monkeypatch):
    """The other half of MC-7e973e: nothing inspected yet stays ``review_image: null``.

    With no earlier success there is no label to keep, and ``editor_state()`` must still be able
    to answer ``image-too-old`` from the record rather than from an absent field.
    """

    async def fake_exec(*args, **kwargs):
        if args and args[0] == "docker" and "inspect" in args:
            return _FakeProcess(returncode=125)
        return _FakeProcess(b"")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setenv("LOCALCI_REVIEW_IMAGE", "localci-review:1")
    worker = Controller(tmp_path)
    dashboard = Controller(tmp_path)
    task = asyncio.create_task(worker.heartbeat())
    try:
        status = await asyncio.wait_for(_status_until(dashboard, lambda status: "review_image" in status), 5)
        assert status["review_image"] is None
        assert worker.review_image is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        dashboard.store.close()
        worker.store.close()
