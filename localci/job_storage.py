"""Where a CI worker's nested Docker keeps its files.

``disk`` (the default) loads the job image archive into every worker: each run unpacks and
writes the same image again. ``hybrid`` writes far less, so more runs fit on one drive:

* The job image is unpacked once, into a volume of its own. Each worker gets a copy-on-write
  clone of it (``cp --reflink``), which shares the image's blocks and takes seconds.
* The nested daemon's volumes, which hold act's workspaces and tool caches, are in memory.

Everything here is an optimisation. When a step fails (a filesystem without reflinks, a
damaged image volume) the run continues with ``disk`` storage, and hybrid storage is tried
again after a pause.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from localci.dependency_cache import docker_host_path

NESTED_DATA = "/var/lib/docker"
NESTED_VOLUMES = f"{NESTED_DATA}/volumes"
RETRY_SECONDS = 15 * 60
PAUSED = "paused after an earlier failure"
FAILURES = (RuntimeError, TimeoutError, OSError)

_READY = ".localci-ready"  # Written last: an image volume without it is incomplete.
_KIND = "localci.job-image"
OWNER = "localci.job-image.owner"

log = logging.getLogger(__name__)
Command = Callable[..., Awaitable[tuple[int, str]]]


@dataclass(frozen=True)
class JobStorage:
    hybrid: bool = False
    memory_gb: int = 0
    cpu_overcommit: float = 1.0

    def capacity(self) -> dict:
        """What the scheduler and the dashboard need to budget runs; empty by default."""
        found: dict = {}
        if self.memory_gb:
            found["job_memory_gb"] = self.memory_gb
        if self.cpu_overcommit != 1:
            found["cpu_overcommit"] = self.cpu_overcommit
        return found


def _number(name: str, default: float, low: float, high: float, kind: type) -> float:
    text = os.environ.get(name, "").strip()
    try:
        value = kind(text) if text else default
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        raise RuntimeError(f"{name} must be a number from {low} to {high}; got {text!r}")
    return value


def job_storage() -> JobStorage:
    """LOCALCI_JOB_STORAGE, LOCALCI_JOB_MEMORY_GB and LOCALCI_CPU_OVERCOMMIT, validated."""
    mode = os.environ.get("LOCALCI_JOB_STORAGE", "").strip() or "disk"
    if mode not in ("disk", "hybrid"):
        raise RuntimeError(f"LOCALCI_JOB_STORAGE must be disk or hybrid; got {mode!r}")
    memory = int(_number("LOCALCI_JOB_MEMORY_GB", 4, 1, 64, int))
    overcommit = float(_number("LOCALCI_CPU_OVERCOMMIT", 1, 1, 4, float))
    hybrid = mode == "hybrid"
    return JobStorage(hybrid, memory if hybrid else 0, overcommit)


def deployment(root: Path) -> str:
    """Labels a deployment's image volumes: services that share a daemon keep their own."""
    return hashlib.sha256(str(root).encode()).hexdigest()[:12]


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _reason(exc: BaseException) -> str:
    """Never empty: the caller takes an empty reason for success."""
    return str(exc) or type(exc).__name__


@dataclass
class JobImages:
    """The unpacked job images. One instance serves every run of the worker service."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    digests: dict[tuple, str] = field(default_factory=dict)
    paused_until: float = 0

    async def start_worker(
        self,
        command: Command,
        *,
        name: str,
        worker_args: list[str],
        worker_image: str,
        runtime_args: list[str],
        archive: Path,
        data_root: Path,
        cancelled: Callable[[], None],
    ) -> str:
        """Start the CI worker ``name`` on a clone of ``archive``'s unpacked image.

        Returns "" on success, else why the caller must start the worker itself. Nothing
        named ``name`` is left behind then. A cancelled run raises, as everywhere else.
        """
        if self._paused():
            return PAUSED
        try:
            helper = await _own_image(command)
            # Clone into the volume that the worker image declares for its Docker data. It
            # is anonymous, so removing the worker removes it, as with ``disk`` storage.
            await command("docker", "create", *worker_args, capture=True, quiet=True)
            _, mounted = await command(
                "docker",
                "inspect",
                "--format",
                '{{range .Mounts}}{{if eq .Destination "' + NESTED_DATA + '"}}{{.Name}}{{end}}{{end}}',
                name,
                capture=True,
                quiet=True,
            )
            if not mounted.strip():
                raise RuntimeError(f"the worker image declares no volume for {NESTED_DATA}")
            # One at a time: clones that compete for the drive all finish late.
            await self._wait_for_turn(cancelled)
            try:
                if self._paused():  # The run before this one failed: do not repeat its work.
                    raise RuntimeError(PAUSED)
                try:
                    volume = await self._image_volume(
                        command, helper, worker_image, runtime_args, archive, data_root
                    )
                    await _run_helper(
                        command,
                        helper,
                        f"test -f /image/{_READY} && cp -a --reflink=always /image/. /clone/ && rm /clone/{_READY}",
                        f"{volume}:/image:ro",
                        f"{mounted.strip()}:/clone",
                    )
                except FAILURES as exc:
                    await asyncio.to_thread(cancelled)
                    self._pause(exc)  # Before the next run gets its turn.
                    raise
            finally:
                self.lock.release()
            await command("docker", "start", name, capture=True, quiet=True)
            return ""
        except FAILURES as exc:
            await command(
                "docker", "rm", "-fv", name, capture=True, check=False, quiet=True, honor_cancel=False
            )
            await asyncio.to_thread(cancelled)  # A cancelled run is no fault of the storage.
            self._pause(exc)
            return _reason(exc)

    async def _wait_for_turn(self, cancelled: Callable[[], None]):
        """Take the lock. Another run may be unpacking the image, so cancelling still works."""
        while True:
            try:
                async with asyncio.timeout(1):
                    await self.lock.acquire()
                return
            except TimeoutError:
                await asyncio.to_thread(cancelled)

    def _paused(self) -> bool:
        return time.monotonic() < self.paused_until

    def _pause(self, exc: BaseException):
        if not self._paused():
            self.paused_until = time.monotonic() + RETRY_SECONDS
            log.warning("Hybrid job storage failed; using disk storage for now: %s", _reason(exc))

    async def _image_volume(
        self,
        command: Command,
        helper: str,
        worker_image: str,
        runtime_args: list[str],
        archive: Path,
        data_root: Path,
    ) -> str:
        """The volume with ``archive`` unpacked by ``worker_image``'s own dockerd."""
        _, image_id = await command(
            "docker", "image", "inspect", "--format", "{{.Id}}", worker_image, capture=True, quiet=True
        )
        info = archive.stat()
        stamp = (str(archive), info.st_size, info.st_mtime_ns, info.st_ino)
        if stamp not in self.digests:
            self.digests = {k: v for k, v in self.digests.items() if k[0] != stamp[0]}
            self.digests[stamp] = await asyncio.to_thread(_digest, archive)
        owner = deployment(await docker_host_path(command, data_root) or data_root)
        parts = "\0".join([self.digests[stamp], image_id.strip(), *runtime_args, owner])
        volume = f"localci-job-image-{hashlib.sha256(parts.encode()).hexdigest()[:24]}"
        code, _ = await command("docker", "volume", "inspect", volume, capture=True, check=False, quiet=True)
        if not code:
            code, _ = await _run_helper(
                command, helper, f"test -f /image/{_READY}", f"{volume}:/image:ro", check=False
            )
            if not code:
                return volume
        await self._build(command, helper, volume, worker_image, runtime_args, archive, owner)
        return volume

    async def _build(
        self,
        command: Command,
        helper: str,
        volume: str,
        worker_image: str,
        runtime_args: list[str],
        archive: Path,
        owner: str,
    ):
        builder = f"localci-job-image-build-{owner}"

        async def discard(*args: str):
            await command(
                "docker", *args, capture=True, check=False, quiet=True, max_seconds=120, honor_cancel=False
            )

        log.info("Unpacking the CI job image %s for hybrid storage", archive.name)
        await discard("rm", "-f", builder)  # Left by a worker service that stopped here.
        await discard("volume", "rm", volume)
        labels = ["--label", f"{_KIND}={archive.stem}", "--label", f"{OWNER}={owner}"]
        try:
            await command("docker", "volume", "create", *labels, volume, capture=True, quiet=True)
            # Ask before writing gigabytes that this filesystem could not clone.
            await _run_helper(
                command,
                helper,
                "echo probe > /image/a && cp --reflink=always /image/a /image/b && rm /image/a /image/b",
                f"{volume}:/image",
            )
            await command(
                "docker",
                "run",
                "-d",
                "--name",
                builder,
                "--label",
                "localci.worker=true",
                "--network",
                "none",
                *runtime_args,
                "--memory=4g",
                "-e",
                "DOCKER_TLS_CERTDIR=",
                "-v",
                f"{volume}:{NESTED_DATA}",
                worker_image,
                "--host=unix:///var/run/docker.sock",
                capture=True,
                quiet=True,
            )
            for _ in range(60):
                code, _ = await command(
                    "docker", "exec", builder, "docker", "info", capture=True, check=False, quiet=True
                )
                if not code:
                    break
                await asyncio.sleep(1)
            else:
                raise RuntimeError("the job image builder did not start")
            await command(
                "docker",
                "exec",
                "-i",
                builder,
                "docker",
                "load",
                stdin_file=archive,
                capture=True,
                quiet=True,
                max_seconds=900,
            )
            # Only a daemon that stopped by itself has flushed its image database.
            await command("docker", "stop", "--time", "60", builder, capture=True, quiet=True)
            _, status = await command(
                "docker", "inspect", "--format", "{{.State.ExitCode}}", builder, capture=True, quiet=True
            )
            if status.strip() != "0":
                raise RuntimeError(f"the job image builder stopped with exit code {status.strip()}")
            await command("docker", "rm", builder, capture=True, quiet=True)
            await _run_helper(command, helper, f"sync -f /image && touch /image/{_READY}", f"{volume}:/image")
        except BaseException:
            await discard("rm", "-f", builder)
            await discard("volume", "rm", volume)
            raise
        _, listing = await command(
            "docker",
            "volume",
            "ls",
            "--quiet",
            "--filter",
            f"label={_KIND}={archive.stem}",
            "--filter",
            f"label={OWNER}={owner}",
            capture=True,
            check=False,
            quiet=True,
        )
        for old in listing.split():
            if old != volume:  # An earlier version. Docker keeps it while a clone reads it.
                await discard("volume", "rm", old)


IMAGES = JobImages()


async def _own_image(command: Command) -> str:
    """The image of this service: its GNU cp clones files and copies every attribute."""
    _, image = await command(
        "docker",
        "inspect",
        "--format",
        "{{.Image}}",
        os.environ.get("HOSTNAME", ""),
        capture=True,
        quiet=True,
    )
    if not image.strip():
        raise RuntimeError("the worker service does not run in a container")
    return image.strip()


async def _run_helper(command: Command, image: str, script: str, *volumes: str, check: bool = True):
    """Run a fixed script on image volumes. It never sees a volume that a job has used."""
    name = f"localci-job-image-helper-{uuid.uuid4().hex}"
    try:
        code, output = await command(
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--label",
            "localci.worker=true",
            "--network",
            "none",
            "--user",
            "0",
            # With a privileged worker, overlayfs marks replaced directories with trusted.*
            # attributes, which cp can neither see nor copy without this capability.
            "--cap-add",
            "SYS_ADMIN",
            *(part for volume in volumes for part in ("-v", volume)),
            "--entrypoint",
            "sh",
            image,
            "-c",
            script,
            capture=True,
            check=False,
            quiet=True,
            max_seconds=300,
        )
    except BaseException:
        # A cancelled or overdue command stops only the Docker client. Left running, the
        # helper would keep the worker's volume in use, and removing the worker would leave it.
        await command(
            "docker",
            "rm",
            "-fv",
            name,
            capture=True,
            check=False,
            quiet=True,
            max_seconds=60,
            honor_cancel=False,
        )
        raise
    if code and check:
        raise RuntimeError("the filesystem could not clone the job image")
    return code, output


async def bounded_image(command: Command, image: str, *, nested: bool) -> str:
    """Pin the inspected local image. Extra VOLUME declarations bypass layer quotas."""
    _, output = await command(
        "docker", "image", "inspect", "--format", "{{json .}}", image, capture=True, quiet=True
    )
    metadata = json.loads(output)
    volumes = set(metadata["Config"].get("Volumes") or ())
    if volumes - ({NESTED_DATA} if nested else set()):
        raise RuntimeError("Storage policy forbids additional anonymous image volumes")
    return metadata["Id"]


async def mount_job_memory(command: Command, name: str, memory_gb: int) -> bool:
    """Put the nested daemon's volumes in memory. Call it before any job starts.

    The mount is made inside the worker: a ``--tmpfs`` there would be hidden by the volume
    that the runtime mounts over its parent. Its pages count towards the worker's memory
    limit, and removing the worker frees them.
    """
    code, _ = await command(
        "docker",
        "exec",
        name,
        "mount",
        "-t",
        "tmpfs",
        "-o",
        f"size={memory_gb}g,mode=0701",
        "tmpfs",
        NESTED_VOLUMES,
        capture=True,
        check=False,
        quiet=True,
    )
    return code == 0
