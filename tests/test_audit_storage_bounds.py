"""S-3: no host-sized allocations or privileged test daemon required."""

import asyncio
import fcntl
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_dependency_cache import pr

from localci import storage_budget as sb
from localci.controller import Controller
from localci.dependency_cache import _cli_main, purge_repo_cache, wiring_for_run
from localci.github import GitHub
from localci.job_storage import bounded_image
from localci.run_limits import DISK_FLOOR
from localci.runner import Runner
from localci.storage_budget import Budget, Device, Pressure
from localci.store import Store


def test_shared_and_split_devices():
    exact = Device(1, DISK_FLOOR + 100, 2 * DISK_FLOOR)
    daemon = Device(2, DISK_FLOOR + 39, 2 * DISK_FLOOR)
    budget = Budget()
    budget.reserve(0, [(exact, 60), (exact, 40)])
    with pytest.raises(Pressure):
        budget.reserve(1, [(exact, 1)])
    budget.release(0)
    with pytest.raises(Pressure):
        budget.reserve(1, [(exact, 60), (daemon, 40)])
    budget.reserve(1, [(exact, 100)])


def test_racing_claims_leave_headroom(caplog):
    ledger = Budget()
    capacity = Device(1, DISK_FLOOR + 100, 4 * DISK_FLOOR)
    barrier = threading.Barrier(2)

    def admit(i):
        barrier.wait()
        try:
            ledger.reserve(i, [(capacity, 70)])
            return True
        except Pressure:
            return False

    with caplog.at_level(logging.INFO), ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(admit, [0, 1])) == [False, True]
        assert len(caplog.records) == 1
        ledger.release(next(iter(ledger.leases)))
        ledger.reserve(2, [(Device(1, 4 * DISK_FLOOR, 4 * DISK_FLOOR), 70)])
    assert "recovered" in caplog.text


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "4097", "xyz"])
def test_invalid_limit(value, monkeypatch):
    monkeypatch.setenv("LOCALCI_LAYER_GIB", value)
    with pytest.raises(ValueError, match="LOCALCI_LAYER_GIB"):
        sb.Policy.read()


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_STORAGE_POLICY", "required")
    root = tmp_path / "data"
    daemon = tmp_path / "daemon"
    slots = tmp_path / "slots"
    monkeypatch.setattr(sb, "SLOTS", slots)
    monkeypatch.setattr(sb, "DAEMON", daemon)
    paths = [root, daemon, slots / "0", root / "mirrors", root / "caches"]
    for path in paths:
        path.mkdir(parents=True)
    devices = {path: Device(i, 8 * sb.GIB, 8 * sb.GIB) for i, path in enumerate(paths)}
    devices[daemon] = Device(1, 32 * sb.GIB, 32 * sb.GIB)
    monkeypatch.setattr(Device, "read", staticmethod(devices.__getitem__))
    mounts = {p: ("/", "ext4", "rw") for p in paths}
    mounts[daemon] = ("/docker/localci-probe", "xfs", "ro,prjquota")
    monkeypatch.setattr(sb, "_mounts", lambda: mounts)
    policy = sb.Storage(root)
    policy.sources = {p: Path("/host") / p.name for p in paths[1:]}
    policy.sources[daemon] = Path("/docker/localci-probe")
    monkeypatch.setattr(sb.updater, "docker", AsyncMock(return_value=(0, "")))
    return policy, devices, mounts


async def test_mount_proof_and_recovery(storage, monkeypatch):
    manager, devices, mounts = storage
    slot = sb.SLOTS / "0"
    work = slot / "localci-work"
    work.mkdir()
    (work / "review-env").touch()
    (work / "ci-secrets").mkdir()
    (slot / "localci-nested").mkdir()
    (slot / "operator-backup").touch()
    inspect = json.dumps(
        [
            dict(Destination=str(k), Source=str(v), Type="bind", RW=k != sb.DAEMON)
            for k, v in manager.sources.items()
        ]
    )
    docker = AsyncMock(
        side_effect=[(0, inspect), (0, "still-running"), (0, "still-running"), (0, ""), (0, "")]
    )
    monkeypatch.setattr(sb.updater, "docker", docker)
    await manager.configure(
        {"DockerRootDir": "/docker", "Driver": "overlay2", "DriverStatus": [["Backing Filesystem", "xfs"]]}
    )
    assert work.exists()
    with pytest.raises(Pressure):
        await manager.acquire()
    lease = await manager.acquire()
    assert lease.slot == 0 and not work.exists() and (slot / "operator-backup").exists()
    assert not (slot / "localci-nested").exists()
    assert manager.available("mirrors")
    assert manager.available("caches")
    for kind in ("mirrors", "caches"):
        path = manager.root / kind
        devices[path] = Device(devices[path].number, sb.GIB - 1, 8 * sb.GIB)
        assert not manager.available(kind)


async def test_unknown_driver_and_unsafe_mounts(storage):
    manager, devices, mounts = storage
    with pytest.raises(Pressure, match="overlay2"):
        await manager.configure({"Driver": "vfs"})
    path = sb.SLOTS / "0"
    for reason in ("duplicate", "oversize", "ordinary", "nested"):
        devices[path] = Device(2, 8 * sb.GIB, 8 * sb.GIB)
        if reason == "duplicate":
            devices[path] = devices[manager.root]
        elif reason == "oversize":
            devices[path] = Device(2, sb.GIB, 100 * sb.GIB)
        elif reason == "ordinary":
            mounts[path] = ("/dir", "ext4", "rw")
        else:
            mounts[path] = ("/", "ext4", "rw")
            mounts[path / "other"] = ("/", "ext4", "rw")
        with pytest.raises(Pressure):
            manager.validate()


async def test_full_daemon_and_bad_cleanup_do_not_claim(storage):
    manager, devices, _ = storage
    manager.validate()
    devices[sb.DAEMON] = Device(1, sb.GIB, 32 * sb.GIB)
    with pytest.raises(Pressure):
        await manager.acquire()
    assert not manager.budget.leases
    devices[sb.DAEMON] = Device(1, 32 * sb.GIB, 32 * sb.GIB)
    work = sb.SLOTS / "0" / "localci-work"
    guard = manager.root / "review-env"
    guard.touch()
    work.symlink_to(manager.root)
    with pytest.raises(Pressure):
        await manager.acquire()
    assert guard.exists()
    work.unlink()
    first, second = await asyncio.gather(manager.acquire(), manager.acquire(), return_exceptions=True)
    assert isinstance(first, sb.Lease) and isinstance(second, Pressure)


async def test_cancel_during_cleanup_waits_before_reuse(storage, monkeypatch):
    manager, _, _ = storage
    manager.validate()
    started, release = threading.Event(), threading.Event()

    def prepare(*args):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(manager, "prepare", prepare)
    task = asyncio.create_task(manager.acquire())
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not manager.budget.leases


async def test_extra_volume_refused():
    image = AsyncMock(return_value=(0, json.dumps({"Id": "fixture", "Config": {"Volumes": {"/cache": {}}}})))
    with pytest.raises(RuntimeError, match="additional"):
        await bounded_image(image, "fixture", nested=True)


@pytest.mark.parametrize("mode,memory", [("disk", False), ("hybrid", True), ("hybrid", False)])
async def test_bounded_runner(storage, monkeypatch, mode, memory):
    manager, _, _ = storage
    manager.validate()
    manager.optional.pop("mirrors")
    monkeypatch.setenv("LOCALCI_JOB_STORAGE", mode)
    monkeypatch.setattr("localci.runner.has_memory", lambda _: memory)
    token = manager.root / "token"
    token.write_text("fixture-token")
    store = Store(manager.root / "db")
    runner = Runner(store, GitHub(token), manager.root, lambda *_: {})
    runner.lease = await manager.acquire()
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("git", "show"):
            if args[2].endswith("config.yaml"):
                return 0, "{}"
            return 0, "on: pull_request\njobs: {t: {runs-on: ubuntu-latest, steps: [{run: echo ok}]}}\n"
        if args[:3] == ("docker", "image", "inspect"):
            return 0, json.dumps({"Id": "fixture", "Config": {"Volumes": {"/var/lib/docker": {}}}})
        if "act" in args:
            runner.completed_jobs = 1
        return int("tmpfs" in args), ""

    runner.command = command
    runner.cleanup = AsyncMock()
    store.enqueue(
        "o/r",
        {**pr(), "title": "Test"},
        {"workflows": [".github/workflows/ci.yml"], "dependency_cache_enabled": True},
    )
    await runner.execute(store.claim({"cpus_per_run": 6, "memory_gb_per_run": 8}))
    assert store.rows("SELECT state FROM runs") == [{"state": "success"}]
    worker = next(a for a in calls if a[:3] == ("docker", "run", "-d"))
    assert "type=bind,src=/host/0/localci-nested,dst=/var/lib/docker" in worker
    assert f"size={8 * sb.GIB}" in worker
    assert any(arg.startswith("/host/caches/v2-") for arg in worker)
    assert not any(a[:2] == ("docker", "volume") for a in calls)
    assert any("tmpfs" in a for a in calls) == memory
    with pytest.raises(BlockingIOError):
        purge_repo_cache(manager.root, "o/r")
    assert await manager.clean(0)
    assert purge_repo_cache(manager.root, "o/r") == 0


def test_cli_purge_requires_drain(tmp_path):
    wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    args = ["--data", str(tmp_path), "purge", "o/r"]
    with (tmp_path / "execution-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _cli_main(args) == 1
    assert _cli_main(args) == 0


async def test_scheduler_releases_after_claim_failure(storage, monkeypatch):
    manager, _, _ = storage
    manager.validate()
    controller = Controller(manager.root)
    controller.storage = manager
    controller.capacity = {"cpus": 16, "memory_gb": 32}
    controller.store.enqueue("o/r", pr(), {})

    def claim(settings):
        assert manager.budget.leases
        raise RuntimeError("fixture")

    monkeypatch.setattr(controller.store, "claim", claim)
    with pytest.raises(RuntimeError, match="fixture"):
        await asyncio.wait_for(controller.schedule(), 3)
    assert not manager.budget.leases


def test_purge_retries_detached_tree(tmp_path, monkeypatch):
    wiring_for_run(tmp_path, "o/r", pr(), enabled=True)
    with monkeypatch.context() as patch:

        def fail(path):
            raise OSError("fixture")

        patch.setattr("localci.dependency_cache.shutil.rmtree", fail)
        with pytest.raises(OSError):
            purge_repo_cache(tmp_path, "o/r")
    assert purge_repo_cache(tmp_path, "o/r") == 0
    assert not list((tmp_path / "caches").iterdir())


def test_unknown_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(sb.shutil, "disk_usage", lambda _: Device(0, 0, 0))
    with pytest.raises(Pressure):
        Device.read(tmp_path)


async def test_capacity_changes_after_startup(storage):
    manager, devices, mounts = storage
    manager.validate()
    for kind in ("mirrors", "caches"):
        path = manager.root / kind
        initial = devices[path]
        devices[path] = devices[manager.root]
        assert not manager.available(kind)
        devices[path] = Device(initial.number, initial.free, 64 * sb.GIB)
        assert not manager.available(kind)
        devices[path] = initial
        assert manager.available(kind)

    # A newly mounted tree must never be traversed during slot cleanup.
    slot = sb.SLOTS / "0"
    nested = slot / "localci-nested"
    nested.mkdir()
    partial = nested / "partial"
    partial.write_bytes(b"partial image")
    mounts[nested] = ("/", "ext4", "rw")
    with pytest.raises(Pressure):
        await manager.acquire()
    assert partial.exists() and not manager.budget.leases
    del mounts[nested]
    assert (await manager.acquire()).slot == 0
    assert not partial.exists()
