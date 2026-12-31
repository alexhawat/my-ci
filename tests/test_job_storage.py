"""Hybrid job storage: image clones, in-memory volumes and the host budget."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from test_dependency_cache import pr

from localci import job_storage as storage_module
from localci.controller import Controller
from localci.github import GitHub
from localci.job_storage import JobImages, JobStorage, job_storage, mount_job_memory
from localci.run_limits import fits_host, has_memory
from localci.runner import Cancelled, Runner
from localci.store import Store

SETTINGS = ("LOCALCI_JOB_STORAGE", "LOCALCI_JOB_MEMORY_GB", "LOCALCI_CPU_OVERCOMMIT")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOSTNAME", "service")
    monkeypatch.setattr("localci.runner.IMAGES", JobImages())


class Docker:
    """Enough of a Docker daemon to follow volumes and containers through one start."""

    def __init__(self, *, reflink=True, exit_code="0", declares_volume=True, load_fails=False):
        self.reflink, self.exit_code, self.declares_volume = reflink, exit_code, declares_volume
        self.load_fails = load_fails
        self.volumes: dict[str, set[str]] = {}  # name -> labels
        self.ready: set[str] = set()
        self.containers: set[str] = set()
        self.loads = self.clones = 0
        self.calls: list[tuple] = []
        self.fail_clone = False
        self.interrupt: BaseException | None = None  # Raised while a clone runs.

    async def __call__(self, *args, check=True, **kwargs):
        self.calls.append(args)
        if self.interrupt and "/clone/" in args[-1]:
            # As in Runner.command: only the client is stopped, the container runs on.
            self.containers.add(args[args.index("--name") + 1] if "--name" in args else "unnamed")
            raise self.interrupt
        if self.interrupt and args[1] == "rm":
            assert kwargs["honor_cancel"] is False  # The run is already cancelled.
        code, output = self.answer(args)
        if code and check:
            raise RuntimeError(f"docker exited {code}; see run log")
        return code, output

    def answer(self, args):  # noqa: PLR0911 - one line per Docker command
        verb = args[1:3]
        if args[1] == "inspect" and args[-1] == "service":
            return 0, "sha256:service\n"
        if args[1] == "inspect" and "ExitCode" in args[3]:
            return 0, self.exit_code
        if args[1] == "inspect":
            return 0, "anonymous\n" if self.declares_volume else "\n"
        if verb == ("image", "inspect"):
            return 0, "sha256:worker\n"
        if verb == ("volume", "inspect"):
            return (0, "[]") if args[3] in self.volumes else (1, "")
        if verb == ("volume", "create"):
            self.volumes[args[-1]] = {a for a in args if a.startswith("localci.job-image")}
        elif verb == ("volume", "rm"):
            self.ready.discard(args[3])
            return (0, "") if self.volumes.pop(args[3], None) is not None else (1, "")
        elif verb == ("volume", "ls"):
            wanted = {a.removeprefix("label=") for a in args if a.startswith("label=")}
            return 0, "\n".join(n for n, labels in self.volumes.items() if wanted <= labels)
        elif args[1] == "create" or args[1:3] == ("run", "-d"):
            self.containers.add(args[args.index("--name") + 1])
        elif args[1] == "rm":
            self.containers.discard(args[-1])
        elif args[1:3] == ("run", "--rm"):
            return self.helper(args)
        elif args[1] == "exec" and args[-1] == "load":
            self.loads += 1
            return int(self.load_fails), ""
        return 0, ""

    def helper(self, args):
        script, image_volume = args[-1], args[args.index("-v") + 1].split(":")[0]
        if "echo probe" in script:
            return int(not self.reflink), ""
        if "touch" in script:
            self.ready.add(image_volume)
        elif image_volume not in self.ready:
            return 1, ""
        elif "/clone/" in script:
            self.clones += 1
            return int(self.fail_clone), ""
        return 0, ""


@pytest.fixture
def start(tmp_path):
    archive = tmp_path / "runner-image.tar"
    archive.write_bytes(b"image one")
    images = JobImages()

    async def run(docker, name="localci-run-1", cancelled=lambda: None):
        return await images.start_worker(
            docker,
            name=name,
            worker_args=["--name", name, "worker:1"],
            worker_image="worker:1",
            runtime_args=["--privileged"],
            archive=archive,
            data_root=tmp_path,
            cancelled=cancelled,
        )

    run.images, run.archive = images, archive
    return run


def test_settings_default_to_disk_and_are_validated(monkeypatch):
    assert job_storage() == JobStorage() and job_storage().capacity() == {}
    monkeypatch.setenv("LOCALCI_JOB_MEMORY_GB", "6")
    assert job_storage().memory_gb == 0  # Only hybrid storage uses it.
    monkeypatch.setenv("LOCALCI_JOB_STORAGE", "hybrid")
    monkeypatch.setenv("LOCALCI_CPU_OVERCOMMIT", "1.5")
    assert job_storage() == JobStorage(True, 6, 1.5)
    assert job_storage().capacity() == {"job_memory_gb": 6, "cpu_overcommit": 1.5}
    for name, bad in zip(SETTINGS, ("memory", "0", "nan"), strict=True):
        with monkeypatch.context() as patch:
            patch.setenv(name, bad)
            with pytest.raises(RuntimeError, match=name):
                job_storage()


async def test_the_image_is_unpacked_once_and_cloned_for_every_run(start):
    docker = Docker()
    results = await asyncio.gather(*(start(docker, f"localci-run-{n}") for n in range(5)))
    assert results == [""] * 5
    assert (docker.loads, docker.clones) == (1, 5)
    assert docker.containers == {f"localci-run-{n}" for n in range(5)}  # The builder is gone.
    # A new service finds the volume and does not build it again.
    start.images.digests.clear()
    assert await start(docker, "localci-run-6") == ""
    assert docker.loads == 1


async def test_clones_go_to_the_workers_own_volume_before_it_starts(start):
    docker = Docker()
    await start(docker)
    clone = next(args for args in docker.calls if "/clone/" in args[-1])
    assert "anonymous:/clone" in clone
    assert any(a.endswith(":/image:ro") for a in clone)  # A run cannot change the shared copy.
    assert clone[clone.index("--network") + 1] == "none"
    order = [args[1] for args in docker.calls if args[1] in ("create", "start")]
    assert order == ["create", "start"]
    assert docker.calls.index(clone) < docker.calls.index(("docker", "start", "localci-run-1"))


async def test_a_new_archive_replaces_only_this_deployments_volume(start):
    docker = Docker()
    await start(docker)
    (old,) = docker.volumes
    other = {"localci.job-image=runner-image", "localci.job-image.owner=another"}
    docker.volumes["localci-job-image-other"] = other
    start.archive.write_bytes(b"image number two")
    assert await start(docker) == ""
    assert docker.loads == 2
    assert old not in docker.volumes and "localci-job-image-other" in docker.volumes


async def test_an_incomplete_volume_is_built_again(start):
    docker = Docker()
    await start(docker)
    docker.ready.clear()  # As when the service stopped halfway through a build.
    assert await start(docker) == ""
    assert docker.loads == 2


@pytest.mark.parametrize(
    "fault", [{"reflink": False}, {"exit_code": "137"}, {"declares_volume": False}, {"load_fails": True}]
)
async def test_a_failure_leaves_nothing_behind_and_pauses(start, fault):
    docker = Docker(**fault)
    assert await start(docker)
    assert not docker.containers
    assert set(docker.volumes) == docker.ready  # Only a finished image may stay.
    if fault == {"reflink": False}:
        assert not docker.loads  # Found out before writing the image.
    before = len(docker.calls)
    assert "paused" in await start(docker)
    assert len(docker.calls) == before
    start.images.paused_until = 0
    docker.reflink, docker.exit_code, docker.declares_volume, docker.load_fails = True, "0", True, False
    assert await start(docker) == ""


@pytest.mark.parametrize("fault", ["load", "clone"])
async def test_runs_that_wait_for_a_failing_one_do_not_repeat_its_work(start, fault):
    docker = Docker(load_fails=fault == "load")
    docker.fail_clone = fault == "clone"
    results = await asyncio.gather(*(start(docker, f"localci-run-{n}") for n in range(5)))
    assert all(results) and results.count("paused after an earlier failure") == 4
    assert (docker.loads, docker.clones) == (1, int(fault == "clone"))
    assert not docker.containers


async def test_a_run_can_be_cancelled_while_it_waits_for_another(start):
    docker = Docker()

    def cancelled():
        raise Cancelled("stopped")

    async with start.images.lock:  # Another run is unpacking the image.
        with pytest.raises(Cancelled):
            async with asyncio.timeout(10):
                await start(docker, cancelled=cancelled)
    assert not docker.containers and not docker.loads
    assert await start(docker) == ""  # Neither paused nor left locked.


async def test_a_cancelled_run_does_not_pause_the_others(start):
    docker = Docker()
    docker.fail_clone = True

    def cancelled():
        raise Cancelled("stopped")

    with pytest.raises(Cancelled):
        await start(docker, cancelled=cancelled)
    assert not docker.containers
    docker.fail_clone = False
    assert await start(docker) == ""


@pytest.mark.parametrize("interrupt", [Cancelled("stopped"), TimeoutError(), asyncio.CancelledError()])
async def test_an_interrupted_clone_stops_its_helper_before_the_worker_is_removed(start, interrupt):
    docker = Docker()
    await start(docker, "localci-run-0")
    docker.interrupt = interrupt
    before = len(docker.calls)

    def cancelled():
        if isinstance(interrupt, Cancelled):
            raise interrupt

    if isinstance(interrupt, TimeoutError):
        # Not "", which the runner would take for success.
        assert await start(docker, cancelled=cancelled) == "TimeoutError"
    else:
        with pytest.raises(type(interrupt)):
            await start(docker, cancelled=cancelled)
    removed = [args[-1] for args in docker.calls[before:] if args[1] == "rm"]
    assert removed[0].startswith("localci-job-image-helper-")
    # A stopped service leaves the worker itself to the runner's own cleanup.
    assert removed[1:] == ([] if isinstance(interrupt, asyncio.CancelledError) else ["localci-run-1"])
    assert docker.containers == {"localci-run-0"} | (set() if removed[1:] else {"localci-run-1"})


async def test_memory_is_mounted_over_the_nested_volumes():
    command = AsyncMock(return_value=(0, ""))
    assert await mount_job_memory(command, "worker", 4)
    assert command.await_args.args[-2:] == ("tmpfs", "/var/lib/docker/volumes")
    assert "size=4g,mode=0701" in command.await_args.args
    command.return_value = (1, "")
    assert not await mount_job_memory(command, "worker", 4)


@pytest.mark.parametrize("case", ["disk", "hybrid", "failed", "low_memory", "image_missing"])
async def test_runner_uses_the_clone_or_loads_the_image(tmp_path, monkeypatch, case):
    if case != "disk":
        monkeypatch.setenv("LOCALCI_JOB_STORAGE", "hybrid")
    monkeypatch.setattr("localci.runner.has_memory", lambda gib: case != "low_memory" or not gib)
    (tmp_path / "token").write_text("fixture-token")
    data = tmp_path / "data"
    store = Store(data / "db")
    runner = Runner(store, GitHub(tmp_path / "token"), data, lambda repo, scope: {})
    calls = []
    start_worker = AsyncMock(return_value="no reflinks" if case == "failed" else "")
    monkeypatch.setattr(JobImages, "start_worker", start_worker)

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("git", "show"):
            if args[2].endswith("config.yaml"):
                return 0, "{}"
            return 0, "on: pull_request\njobs: {t: {runs-on: ubuntu-latest, steps: [{run: echo ok}]}}\n"
        if "act" in args:
            runner.completed_jobs = 1
        return int(case == "image_missing" and args[-3:-1] == ("image", "inspect")), ""

    runner.command = command
    runner.cleanup = AsyncMock()
    store.enqueue("o/r", {**pr(), "title": "Test"}, {"workflows": [".github/workflows/ci.yml"]})
    await runner.execute(store.claim({"cpus_per_run": 6, "memory_gb_per_run": 8}))
    assert store.rows("SELECT state FROM runs") == [{"state": "success"}]

    started = [args for args in calls if args[:3] == ("docker", "run", "-d")]
    loaded = any("load" in " ".join(args) for args in calls)
    mounted = any("tmpfs" in args for args in calls)
    assert bool(started) == (case in ("disk", "failed"))
    assert start_worker.await_count == (case != "disk")
    assert loaded == (case in ("disk", "failed", "image_missing"))
    assert mounted == (case not in ("disk", "low_memory"))
    worker = started[0] if started else start_worker.await_args.kwargs["worker_args"]
    limit = next(a for a in worker if a.startswith("--memory="))
    assert float(limit.removeprefix("--memory=").rstrip("g")) == (12 if mounted else 8)


def test_host_budget_counts_job_memory_and_overcommits_only_cpus():
    run = {"cpus_per_run": 6, "memory_gb_per_run": 8}
    host = {"cpus": 32, "memory_gb": 125}
    assert fits_host(host, [run] * 5) == (True, True)
    assert fits_host(host, [run] * 6) == (False, True)
    hybrid = {**host, "job_memory_gb": 4, "cpu_overcommit": 2}
    assert fits_host(hybrid, [run] * 10) == (True, True)
    assert fits_host(hybrid, [run] * 11) == (False, False)
    assert fits_host({"cpus": 1, "memory_gb": 1}, [{"cpus_per_run": 1, "memory_gb_per_run": 2}]) == (
        True,
        True,
    )


def test_default_run_memory_leaves_room_for_job_memory(tmp_path):
    capacity = {"cpus": 8, "memory_gb": 16, "job_memory_gb": 4}
    settings = Store(tmp_path / "db").settings(capacity)
    assert settings["memory_gb_per_run"] == 8
    assert fits_host(capacity, [settings]) == (True, True)


def test_available_memory_is_read_from_the_host(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 33554432 kB\nMemAvailable:   12582912 kB\n")
    assert has_memory(12, meminfo) and not has_memory(13, meminfo)
    assert has_memory(999, tmp_path / "missing")


async def test_scheduler_waits_for_free_memory_but_never_starves(tmp_path, monkeypatch):
    free = {"value": False}
    asked = []

    def available(gib):
        asked.append(gib)
        return free["value"]

    monkeypatch.setattr("localci.controller.has_memory", available)
    c = Controller(tmp_path)
    c.capacity = {"cpus": 32, "memory_gb": 125, "job_memory_gb": 4, "cpu_overcommit": 2}
    c.store.save_settings(
        {"max_parallel_runs": 3, "cpus_per_run": 6, "memory_gb_per_run": 8, "paused": False}
    )
    for n in range(1, 4):
        c.store.enqueue("o/r", pr(n), {})
    started, release = [], asyncio.Event()

    async def execute(run):
        started.append(run)
        await release.wait()
        c.store.finish(run["id"], "success", "done")

    async def until(predicate):
        async with asyncio.timeout(5):
            while not predicate():  # noqa: ASYNC110  (observes the scheduler loop from outside)
                await asyncio.sleep(0.05)

    c.execute_run = execute
    task = asyncio.create_task(c.schedule())
    try:
        await until(lambda: "free host memory" in c.capacity_error)
        assert len(started) == 1 and set(asked) == {12}
        free["value"] = True
        await until(lambda: len(started) == 3)
        await until(lambda: not c.capacity_error)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_compose_passes_the_settings_to_the_worker_only():
    services = yaml.safe_load((Path(storage_module.__file__).parents[1] / "compose.yaml").read_text())[
        "services"
    ]
    for name in SETTINGS:
        assert services["worker"]["environment"][name] == "${" + name + ":-}"
        assert name not in services["app"]["environment"]
