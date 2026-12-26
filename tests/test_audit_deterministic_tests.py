"""Exercise the real command watchdog with startup and shutdown under test control."""

import asyncio
import sys
import threading

import pytest

from tests.test_responsiveness import CommandGate
from tests.test_runner_regressions import log_runner


@pytest.mark.parametrize("outcome", ["release", "cancel", "stall"])
async def test_delayed_command_cleanup(tmp_path, monkeypatch, outcome):
    runner = log_runner(tmp_path)
    gate = CommandGate(monkeypatch)
    starting = asyncio.Event()
    proceed = asyncio.Event()
    spawn = asyncio.create_subprocess_exec

    async def delayed(*args, **kwargs):
        starting.set()
        await proceed.wait()
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed)
    task = asyncio.create_task(runner.command(sys.executable, "-c", gate.script + "print('finished')"))
    loop = asyncio.get_running_loop()
    expired = threading.Event()

    def expire():
        loop.call_soon_threadsafe(task.cancel)
        expired.set()

    watchdog = threading.Timer(0.1 if outcome == "stall" else 10, expire)
    try:
        async with asyncio.timeout(15):
            await starting.wait()
            assert not gate.ready.is_set()
            proceed.set()
            await gate.ready.wait()
            assert gate.process.returncode is None
            watchdog.start()
            if outcome == "release":
                gate.release()
                await task
                assert "finished" in runner.log_path.read_text()
                assert gate.process.returncode == 0
            else:
                if outcome == "cancel":
                    task.cancel()
                else:
                    # Block the loop itself. A timeout scheduled on it cannot rescue us.
                    assert expired.wait(5), "independent watchdog failed"
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert task.cancelled()
                assert gate.process.returncode == -9
            assert expired.is_set() == (outcome == "stall")
    finally:
        watchdog.cancel()
        if watchdog.ident is not None:
            watchdog.join()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        runner.store.close()
