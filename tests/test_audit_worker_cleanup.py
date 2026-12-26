import asyncio
import shutil
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from localci.runner import Runner
from localci.store import Store
from tests.test_service import pr


def test_worker_binds():
    services = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    assert services["worker"]["stop_grace_period"] == "2m"
    extra = yaml.safe_load(Path("compose.lightweight.yaml").read_text())["services"]
    for service, count in [(services["runtime-init"], 1), (services["worker"], 2), (extra["worker"], 1)]:
        mounts = [
            v for v in service["volumes"] if isinstance(v, dict) and v["source"].startswith("./runtime/")
        ]
        assert len(mounts) == count
        for mount in mounts:
            assert mount["type"] == "bind" and mount["read_only"]
            assert mount["bind"]["create_host_path"] is False


@pytest.mark.parametrize("reason", [None, "worker_interrupted"])
async def test_secrets_before_teardown(tmp_path, reason, monkeypatch):
    runner = Runner(Mock(), Mock(), tmp_path, Mock())
    runner.log = Mock()
    work = tmp_path / "work" / "fixture"
    (work / "ci-secrets").mkdir(parents=True)
    (work / "ci-secrets" / "fixture.secrets").touch()
    (work / "review-env").touch()
    seen = []
    rmtree = shutil.rmtree

    def delayed(path, **kwargs):
        if path == work:
            seen.append((work / "ci-secrets").exists() or (work / "review-env").exists())
        rmtree(path, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", delayed)

    async def slow(name):
        seen.append(work.exists())
        await asyncio.sleep(0)

    runner.cleanup = slow
    await runner._finalize("fixture", work, ("review", "ci"), None, "error", "fixture", reason)
    assert seen == [False, False, False]
    runner.store.finish.assert_called_once()


async def test_sweep_preserves_live_leases(tmp_path):
    store = Store(tmp_path / "db")
    stale = store.enqueue("owner/repo", pr(), {})
    assert store.claim()["id"] == stale
    store.finish(stale, "success", "fixture")
    active = store.enqueue("owner/repo", {**pr(), "number": 12345}, {})
    assert store.claim()["id"] == active
    orphan = uuid.uuid4().hex
    for attempt, finished in [(active, None), (stale, 2)]:
        store.execute(
            """INSERT INTO lane_attempts(id, repo, number, lane, kind, head_before, started, finished)
               VALUES (?, 'owner/repo', 1, 'fixture', 'fix', '', 1, ?)""",
            (attempt, finished),
        )
    runner = Runner(store, Mock(), tmp_path, Mock())
    runner._quiet_docker = AsyncMock(
        side_effect=[
            f"{'1' * 64} localci-run-{active}\n{'2' * 64} localci-lane-fix-{active}\n"
            f"{'3' * 64} localci-run-{stale}-review\n{'4' * 64} unrelated\n"
            f"{'7' * 64} localci-lane-fix-{stale}\n{'8' * 64} localci-run-{orphan}\n",
            "",
            "",
            f"{'5' * 64} localci-run-{active}\n{'6' * 64} localci-run-{stale}\n",
            "",
        ]
    )
    await runner.cleanup_networks()
    store.close()
    calls = [c.args for c in runner._quiet_docker.call_args_list]
    assert [args[-1] for args in calls if "rm" in args] == ["3" * 64, "7" * 64, "6" * 64]
    assert all("label=localci.worker=true" in args for args in calls if "rm" not in args)


async def test_failed_removal_retries_and_checks_exit_status(tmp_path, monkeypatch):
    runner = Runner(Mock(), Mock(), tmp_path, Mock())
    child = Mock(returncode=1, communicate=AsyncMock(return_value=(b"misleading", b"")))
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert await runner.cleanup("localci-run-fixture") is False
    assert spawn.await_count == 4


async def test_timeout_kills_and_reaps_docker(tmp_path, monkeypatch):
    runner = Runner(Mock(), Mock(), tmp_path, Mock())
    child = Mock(communicate=AsyncMock(side_effect=[TimeoutError(), (b"", b"")]))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    assert await runner._quiet_docker("ps") is None
    child.kill.assert_called_once()
    assert child.communicate.await_count == 2


async def test_next_sweep_retries_failed_startup_removal(tmp_path):
    runner = Runner(Mock(), Mock(), tmp_path, Mock())
    runner.store.rows.side_effect = [[{"active": True}], [{"active": False}]]
    identifier = "f" * 64
    listing = f"{identifier} localci-run-{uuid.uuid4().hex}"
    runner._quiet_docker = AsyncMock(
        side_effect=[listing, None, identifier, None, identifier, "", listing, "", ""]
    )
    await runner.cleanup_networks(startup=True)
    await runner.cleanup_networks()
    assert sum(c.args == ("rm", "-fv", identifier) for c in runner._quiet_docker.call_args_list) == 3
