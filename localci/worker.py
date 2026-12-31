"""Independent execution service; the dashboard owns no run lifecycle."""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from localci import github_status
from localci.agent_sandbox import fallback_models
from localci.auto_merge import AutoMerger
from localci.controller import Controller, worker_instance
from localci.failure_memory import retention_days
from localci.job_storage import job_storage
from localci.lane_agent import OpenCodeEngine, run_command
from localci.lane_engine import LaneEngine
from localci.lane_fix import Fixer, sweep_attempts
from localci.log_context import log_context
from localci.service_logs import retain_logs

log = logging.getLogger("localci.worker")

ROOT = Path(os.environ.get("LOCALCI_DATA", "/data"))


@contextmanager
def worker_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / "execution-worker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("An execution worker already owns this data directory") from None
        yield


def healthy(root: Path) -> bool:
    try:
        with sqlite3.connect(f"file:{root / 'localci.db'}?mode=ro", uri=True, timeout=5) as db:
            row = db.execute("SELECT value FROM settings WHERE key='worker_status'").fetchone()
        status = json.loads(row[0]) if row else {}
        return bool(
            status.get("instance") == worker_instance()
            and status.get("heartbeat")
            and 0 <= time.time() - status["heartbeat"] < 30
        )
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


async def serve(root: Path, stop: asyncio.Event | None = None):
    with worker_lock(root):
        if stop is None:
            retain_logs(root, "worker")
        log.info("Execution worker starting", extra=log_context("worker-lifecycle"))
        fallback_models()  # Validate worker configuration before starting any tasks.
        job_storage()
        controller = Controller(root, failure_memory_days=retention_days())
        if not controller.failure_memory_days:
            # Now, not at the first prune: that waits for GitHub, and records are served until then.
            await asyncio.to_thread(controller.store.clear_failure_memory)
        # No fix runs yet: remove what a crashed one left, its decrypted env file included.
        await asyncio.to_thread(sweep_attempts, root)
        stopped = stop or asyncio.Event()
        loop = asyncio.get_running_loop()
        if stop is None:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stopped.set)
        tasks = [
            asyncio.create_task(controller.monitor()),
            asyncio.create_task(controller.worker()),
            asyncio.create_task(github_status.monitor(controller.store)),
            asyncio.create_task(controller.index_legacy_logs()),
            # Only this exclusive service merges, so two processes can never race a merge.
            asyncio.create_task(
                AutoMerger(controller.store, controller.github, on_merged=controller.wake.set).loop()
            ),
            # Likewise only this service retargets, fixes and merges pull requests for a lane.
            asyncio.create_task(
                LaneEngine(
                    controller.store,
                    controller.github,
                    runner_factory=None,
                    fixer=lane_fixer(controller),
                    on_merged=controller.wake.set,
                    failure_memory=controller.failure_memory_days > 0,
                ).loop()
            ),
        ]
        shutdown = asyncio.create_task(stopped.wait())
        try:
            done, _ = await asyncio.wait([*tasks, shutdown], return_when=asyncio.FIRST_COMPLETED)
            if shutdown not in done:
                for task in done:
                    task.result()
                raise RuntimeError("Execution service task stopped unexpectedly")
        except Exception:
            log.exception("Execution worker failed", extra=log_context("worker-lifecycle"))
            raise
        finally:
            for task in [*tasks, shutdown]:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(shutdown, return_exceptions=True)
            await asyncio.to_thread(
                controller.store.execute,
                "INSERT INTO settings VALUES('worker_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({**controller.status(), "heartbeat": 0}),),
            )
            await asyncio.to_thread(controller.store.close)
            log.info("Execution worker stopped", extra=log_context("worker-lifecycle"))


def lane_fixer(controller: Controller) -> Fixer:
    """The lane fix agent: a container from the review image, the review's share of the
    host (2 CPUs, 4 GB), and inference through the worker's provider relay."""
    engine = OpenCodeEngine(
        run_command, image=os.environ.get("LOCALCI_REVIEW_IMAGE", ""), cpus=2, memory_gb=4
    )
    return Fixer(
        root=controller.root,
        engine=engine,
        secrets=controller.secrets,
        token=controller.github.token,
        ready=controller.containers_swept.wait,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        raise SystemExit(0 if healthy(ROOT) else 1)
    asyncio.run(serve(ROOT))


if __name__ == "__main__":
    main()
