"""Worker-owned storage reservations. The service holds worker_lock across all claims."""

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from localci import updater
from localci.run_limits import DISK_FLOOR

GIB = 1 << 30
DAEMON = Path("/localci-daemon")
SLOTS = Path("/localci-slots")
log = logging.getLogger(__name__)


class Pressure(RuntimeError):
    """Only operator-safe messages, never host paths or command output."""


@dataclass(frozen=True)
class Device:
    number: int
    free: int
    total: int

    @classmethod
    def read(cls, path: Path):
        usage = shutil.disk_usage(path)
        if usage.total <= 0:
            raise Pressure("Storage capacity unavailable")
        return cls(path.stat().st_dev, usage.free, usage.total)


@dataclass
class Budget:
    leases: dict[int, dict[int, int]] = field(default_factory=dict)
    warnings: dict[str, float] = field(default_factory=dict)
    lock: threading.RLock = field(default_factory=threading.RLock)

    def report(self, key: str, message: str):
        with self.lock:
            now = time.monotonic()
            if message:
                if key not in self.warnings or now - self.warnings[key] >= 300:
                    log.warning("Storage %s: %s", key, message)
                    self.warnings[key] = now
            elif self.warnings.pop(key, None) is not None:
                log.info("Storage %s recovered", key)

    def reserve(self, slot: int, charges: list[tuple[Device, int]]):
        with self.lock:
            if slot in self.leases:
                raise Pressure("Storage slot busy")
            requested = {}
            devices = {}
            for device, amount in charges:
                key = device.number
                requested[key] = requested.get(key, 0) + amount
                if key not in devices or devices[key].free > device.free:
                    devices[key] = device
            for key, device in devices.items():
                reserved = sum(lease.get(key, 0) for lease in self.leases.values())
                headroom = device.free - reserved - requested[key] - DISK_FLOOR
                message = f"device {key} has {headroom} bytes above reserve"
                self.report(str(key), message if headroom < device.total // 10 else "")
                log.debug("Storage %s", message)
                if headroom < 0:
                    raise Pressure("Free storage or reduce concurrent runs")
            self.leases[slot] = requested

    def release(self, slot: int):
        with self.lock:
            self.leases.pop(slot, None)


def _limit(name: str, default: int) -> int:
    raw = os.getenv(name) or str(default)
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 4 or not 1 <= int(raw) <= 4096:
        raise ValueError(f"{name} must be 1 to 4096 GiB")
    return int(raw) * GIB


@dataclass(frozen=True)
class Policy:
    required: bool
    slot: int
    layer: int
    mirrors: int
    caches: int

    @classmethod
    def read(cls):
        mode = os.getenv("LOCALCI_STORAGE_POLICY") or "advisory"
        if mode not in {"advisory", "required"}:
            raise ValueError("LOCALCI_STORAGE_POLICY must be advisory or required")
        return cls(
            mode == "required",
            _limit("LOCALCI_SLOT_GIB", 32),
            _limit("LOCALCI_LAYER_GIB", 8),
            _limit("LOCALCI_MIRRORS_GIB", 16),
            _limit("LOCALCI_CACHES_GIB", 16),
        )


@dataclass(frozen=True)
class Lease:
    slot: int
    path: Path
    source: Path
    layer: int
    storage: "Storage"

    def layer_args(self) -> list[str]:
        return ["--storage-opt", f"size={self.layer}", "--label", f"localci.storage.slot={self.slot}"]

    def worker_args(self) -> list[str]:
        return [
            *self.layer_args(),
            "--log-driver=none",
            "--mount",
            f"type=bind,src={self.source}/localci-nested,dst=/var/lib/docker",
        ]


def _mounts() -> dict[Path, tuple[str, str, str]]:
    result = {}
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields, filesystem = left.split(), right.split()
        result[Path(fields[4])] = fields[3], filesystem[0], filesystem[2]
    return result


def _isolated(path: Path, limit: int, excluded: set[int]) -> Device:
    # A bind of an ordinary directory has a subdirectory as its mount root.
    mounts = _mounts()
    root, fs, _ = mounts.get(path, ("", "", ""))
    device = Device.read(path)
    if (
        path.resolve(strict=True) != path
        or root != "/"
        or fs not in {"ext4", "xfs"}
        or any(p != path and p.is_relative_to(path) for p in mounts)
        or device.number in excluded
        or device.total > limit
        or device.total <= DISK_FLOOR
    ):
        raise Pressure("Expected a dedicated, size-limited ext4 or XFS filesystem")
    return device


class Storage:
    def __init__(self, root: Path):
        self.root = root
        self.policy = Policy.read()
        self.lock = asyncio.Lock()
        self.budget = Budget()
        self.sources: dict[Path, Path] = {}
        self.slots: dict[int, int] = {}
        self.uncertain: set[int] = set()
        self.optional: dict[str, Path] = {}
        self.optional_devices: dict[str, int] = {}

    async def configure(self, info: dict):
        if not self.policy.required:
            log.warning(
                "Advisory storage: job writes are unbounded. Configure LOCALCI_STORAGE_POLICY=required for hard limits"
            )
            return
        if info.get("Driver") != "overlay2" or ["Backing Filesystem", "xfs"] not in info.get(
            "DriverStatus", []
        ):
            raise Pressure("Required storage needs classic Docker overlay2 on XFS with project quotas")
        code, output = await updater.docker(
            "inspect", "--format", "{{json .Mounts}}", os.getenv("HOSTNAME", "")
        )
        if code:
            raise Pressure("Cannot verify worker storage mounts")
        self.sources = {
            Path(m["Destination"]): Path(m["Source"])
            for m in json.loads(output)
            if m["Type"] == "bind"
            and m["RW"] == (Path(m["Destination"]) != DAEMON)
            and not set(",:").intersection(m["Source"])
        }
        if self.sources.get(DAEMON) != Path(info["DockerRootDir"]) / "localci-probe":
            raise Pressure("Bind the daemon localci-probe directory read-only")
        await asyncio.to_thread(self.validate)
        for slot in self.slots:
            await self.clean(slot)

    def validate(self):
        root, fs, options = _mounts().get(DAEMON, ("", "", ""))
        if not root.endswith("/localci-probe"):
            raise Pressure("Expected a probe directory on the daemon filesystem")
        if fs != "xfs" or not {"prjquota", "pquota"}.intersection(options.split(",")):
            raise Pressure("Docker storage needs XFS project quota enforcement")
        excluded = {Device.read(self.root).number, Device.read(DAEMON).number}
        for path in self.sources:
            if path.parent == SLOTS and path.name.isdecimal() and path.name == str(int(path.name)):
                device = _isolated(path, self.policy.slot, excluded)
                excluded.add(device.number)
                self.slots[int(path.name)] = device.number
        if not self.slots:
            raise Pressure("Mount a dedicated job filesystem at /localci-slots/0")
        for kind in ("mirrors", "caches"):
            path = self.root / kind
            if path in self.sources:
                try:
                    device = _isolated(path, getattr(self.policy, kind), excluded)
                except (Pressure, OSError):
                    self.budget.report(kind, "Persistence disabled: verify dedicated filesystem")
                    continue
                excluded.add(device.number)
                self.optional[kind] = self.sources[path]
                self.optional_devices[kind] = device.number
            else:
                self.budget.report(kind, "Persistence disabled: mount a dedicated filesystem")

    def available(self, kind: str) -> bool:
        if not self.policy.required:
            return True
        if kind not in self.optional:
            return False
        try:
            path = self.root / kind
            device = _isolated(path, getattr(self.policy, kind), set())
            ok = device.number == self.optional_devices[kind] and device.free >= max(
                DISK_FLOOR, device.total // 10
            )
        except (Pressure, OSError):
            ok = False
        self.budget.report(kind, "" if ok else "Persistence disabled under pressure")
        return ok

    async def acquire(self) -> Lease | None:
        if not self.policy.required:
            return None
        async with self.lock:
            for slot in tuple(self.uncertain):
                if slot in self.budget.leases or not await self.clean(slot):
                    raise Pressure("Cannot account for surviving worker containers")
            for slot in self.slots:
                if slot in self.budget.leases:
                    continue
                if not await self.clean(slot):
                    if slot in self.uncertain:
                        raise Pressure("Cannot account for surviving worker containers")
                    continue
                path = SLOTS / str(slot)
                # Review and CI can overlap. Reserve for both layers plus metadata,
                # and separately for bounded artifacts, wire staging and logs.
                self.budget.reserve(
                    slot, [(Device.read(self.root), GIB), (Device.read(DAEMON), 2 * self.policy.layer + GIB)]
                )
                return Lease(slot, path, self.sources[path], self.policy.layer, self)
        raise Pressure("No safe storage slot available. Check mounts, free space and container cleanup")

    async def clean(self, slot: int) -> bool:
        key = f"slot {slot}"
        self.uncertain.add(slot)
        try:
            code, output = await updater.docker("ps", "-aq", "--filter", f"label=localci.storage.slot={slot}")
            if code or output.strip():
                self.budget.report(key, "Inspect surviving containers before reuse")
                return False
            self.uncertain.discard(slot)
            # Keep the lease until deletion has stopped, even on shutdown.
            task = asyncio.create_task(asyncio.to_thread(self.prepare, SLOTS / str(slot), self.slots[slot]))
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(asyncio.gather(task, return_exceptions=True))
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                task.exception()
                raise asyncio.CancelledError
            task.result()
            for marker in self.root.glob(f".localci-cache-slot-{slot}-v2-*"):
                marker.unlink(missing_ok=True)
        except (Pressure, OSError):
            self.budget.report(key, "Check slot capacity, mount and cleanup")
            return False
        self.budget.report(key, "")
        return True

    def prepare(self, path: Path, number: int):
        # Recheck mount topology before recursive deletion, even on a previously valid slot.
        device = _isolated(path, self.policy.slot, set())
        if device.number != number:
            raise Pressure("Job filesystem changed")
        work = path / "localci-work"
        if work.is_symlink():
            raise Pressure("Unsafe slot contents")
        if work.exists():
            (work / "review-env").unlink(missing_ok=True)
            secrets = work / "ci-secrets"
            if secrets.exists():
                shutil.rmtree(secrets)
        for child in ("localci-work", "localci-nested"):
            folder = path / child
            if folder.exists() or folder.is_symlink():
                shutil.rmtree(folder)
        device = Device.read(path)
        if device.free < max(device.total * 9 // 10, DISK_FLOOR):
            raise Pressure("Free the job filesystem")
