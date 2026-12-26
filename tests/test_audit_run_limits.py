import asyncio
import json
import sys
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from localci.controller import Controller
from localci.run_limits import ArchiveTooLarge
from tests.run_limits_fixtures import archive
from tests.test_runner_regressions import ReviewFlow, log_runner


@pytest.mark.parametrize("sysbox", [False, True])
@pytest.mark.parametrize("limit", ["bytes", "entries", "disk"])
async def test_job_budgets(tmp_path, monkeypatch, sysbox, limit):
    runner = log_runner(tmp_path)
    dest = tmp_path / "ci"
    dest.mkdir()
    entries = {"first": b"ab"}

    async def command(*args, stdout_file, **kwargs):
        assert args[1] == ("exec" if sysbox else "cp")
        assert "-" in args
        stdout_file.write_bytes(archive(entries))
        return 0, ""

    runner.command = command
    runner.artifacts.bytes_left = 4 if limit == "bytes" else 100
    runner.artifacts.entries_left = 33 if limit == "entries" else 100
    await runner.copy_artifacts_from_worker("worker", dest, sysbox)
    entries = {str(i): b"" for i in range(31)} | {"last": b"cd"}
    await runner.copy_artifacts_from_worker("worker", dest, sysbox)
    assert (dest / "last").read_bytes() == b"cd"
    if limit == "disk":
        monkeypatch.setattr("localci.run_limits.has_space", Mock(side_effect=[True, False]))
    entries = {"extra": b"x", "extra2": b"x"}
    with pytest.raises(RuntimeError, match=limit):
        await runner.copy_artifacts_from_worker("worker", dest, sysbox)
    assert (dest / "first").read_bytes() == b"ab"
    assert not list(dest.glob("extra*"))
    assert not list(tmp_path.glob(".localci-*"))


async def test_wire_limit(tmp_path):
    runner = log_runner(tmp_path)
    output = tmp_path / "archive"
    with pytest.raises(ArchiveTooLarge, match="archive"):
        await asyncio.wait_for(
            runner.command(
                sys.executable,
                "-c",
                "import sys; sys.stdout.buffer.write(b'x'*2000000)",
                stdout_file=output,
                stdout_limit=80000,
            ),
            5,
        )
    assert output.stat().st_size <= 80000


def test_log_marker(tmp_path, monkeypatch):
    runner = log_runner(tmp_path, ["FIXTURE_SECRET"])
    monkeypatch.setattr("localci.runner.LOG_LIMIT", 128)
    runner.log("FIXTURE_SECRET\n")
    for _ in range(3):
        runner.log("é" * 80)
    data = runner.log_path.read_bytes()
    assert len(data) <= 128 and data.count(b"log truncated") == 1
    assert b"FIXTURE_SECRET" not in data
    assert len(runner.store.rows("SELECT 1 FROM run_events WHERE message='[log truncated]'")) == 1


async def test_claim_recovers(tmp_path, monkeypatch):
    controller = Controller(tmp_path)
    controller.capacity = {"cpus": 16, "memory_gb": 32}
    claim = Mock(return_value=None)
    monkeypatch.setattr(controller.store, "claim", claim)
    monkeypatch.setattr("localci.controller.has_space", Mock(side_effect=[False, True]))
    errors = []

    async def tick(seconds):
        errors.append(controller.capacity_error)
        if len(errors) == 1:
            claim.assert_not_called()
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        await controller.schedule()
    claim.assert_called_once()
    assert errors == ["Low disk space. Free worker storage before starting new runs.", ""]


async def test_large_snapshot_and_secrets_leave_loop_free(tmp_path, monkeypatch):
    runner = log_runner(tmp_path)
    runner.run["snapshot"] = json.dumps({"x": "x" * 10_000_000})
    main = threading.get_ident()
    seen = []
    loads = json.loads
    progressed = threading.Event()
    loop = asyncio.get_running_loop()

    def parse(data, *args, **kwargs):
        if len(data) > 10_000_000:
            loop.call_soon_threadsafe(progressed.set)
            seen.append(threading.get_ident() != main and progressed.wait(2))
        return loads(data, *args, **kwargs)

    def secrets(*args):
        seen.append(threading.get_ident() != main)
        raise RuntimeError("fixture stop")

    monkeypatch.setattr(json, "loads", parse)
    monkeypatch.setattr(runner.github, "token", lambda: "")
    runner.secret_reader = secrets

    runner.cleanup = AsyncMock()
    await runner.execute(runner.run)
    assert seen == [True, True]


@pytest.mark.parametrize("sysbox", [False, True])
async def test_real_pipe_budget_across_jobs(tmp_path, monkeypatch, sysbox):
    runner = log_runner(tmp_path)
    dest = tmp_path / "ci"
    dest.mkdir()
    payload = archive({"proof": b"ok"})
    (tmp_path / "fixture.tar").write_bytes(payload)
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$1" in cp|exec) /bin/cat "$(dirname "$0")/fixture.tar" ;; *) exit 2 ;; esac\n'
    )
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    runner.artifacts.wire_left = len(payload) * 2 - 1
    await runner.copy_artifacts_from_worker("worker", dest, sysbox)
    assert (dest / "proof").read_bytes() == b"ok"
    with pytest.raises(ArchiveTooLarge, match="archive"):
        await runner.copy_artifacts_from_worker("worker", dest, sysbox)
    assert not list(tmp_path.glob(".localci-*"))


@pytest.mark.parametrize(
    "entries",
    [
        {"review.json": b"{}"},
        {"review.json": b"123"},
        {"other": b""},
        {"review.json": b"{}", "extra": b""},
        {},
    ],
)
async def test_review_tar_bounds(tmp_path, entries):
    runner = log_runner(tmp_path)
    dest = tmp_path / "report"

    async def command(*args, stdout_file, stdout_limit, **kwargs):
        assert args == ("docker", "cp", "worker:/tmp/review.json", "-")
        assert stdout_limit == 65538
        stdout_file.write_bytes(archive(entries))
        return 0, ""

    runner.command = command
    data = await runner.copy_review_export("worker", "review.json", dest, 2)
    if entries == {"review.json": b"{}"}:
        assert data == dest.read_bytes() == b"{}"
    else:
        assert data is None and not dest.exists()
    assert not list(tmp_path.glob(".localci-*"))


async def test_oversized_optional_export_keeps_review(tmp_path, monkeypatch):
    flow = ReviewFlow(tmp_path, monkeypatch)
    rejected = []

    async def command(*args, **kwargs):
        if args[:2] == ("docker", "cp") and args[2].endswith(":/tmp/mergecraft-metrics.json"):
            rejected.append(kwargs["stdout_file"])
            rejected[0].write_bytes(b"partial")
            raise ArchiveTooLarge("archive limit")
        return await flow.command(*args, **kwargs)

    flow.runner.command = command
    row = await flow.execute()
    reports = flow.runner.root / "artifacts" / flow.rid
    assert row["state"] == "success"
    assert (reports / "mergecraft.json").is_file()
    assert not (reports / "mergecraft-metrics.json").exists()
    assert len(rejected) == 1 and not rejected[0].exists()
