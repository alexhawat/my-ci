"""Unit and integration tests for persistent per-repo bare git mirrors."""

import asyncio
import os
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

from localci.git_mirror import (
    checkout_from_mirror,
    ensure_mirror,
    git_mirrors_enabled,
    mirror_path,
    scrub_mirror_credentials,
)
from localci.github import GitHub
from localci.runner import Runner
from localci.store import Store
from tests.lane_fix_support import GIT_ENV, make_origin
from tests.test_service import pr


def _origin_url(origin: Path):
    def remote(_repo: str) -> str:
        return str(origin)

    return remote


async def git_command(
    directory: Path | None, *args: str, env: dict | None = None, check: bool = True
) -> tuple[int, str]:
    merged = {**os.environ, **GIT_ENV, **(env or {})}
    command = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=directory,
        env=merged,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await command.communicate()
    if check and command.returncode != 0:
        raise AssertionError(stderr.decode(errors="replace"))
    return command.returncode, stdout.decode(errors="replace")


async def git_shell(*args: str, **kwargs):
    if args and args[0] == "git":
        args = args[1:]
    workdir = kwargs.get("cwd")
    check = kwargs.get("check", True)
    capture = kwargs.get("capture", False)
    code, out = await git_command(workdir, *args, env=kwargs.get("env"), check=False)
    if check and code != 0:
        raise AssertionError((args, code, out))
    if capture:
        return code, out
    return code, out


def test_git_mirrors_enabled_defaults_and_overrides(monkeypatch):
    assert git_mirrors_enabled()
    assert git_mirrors_enabled({})
    monkeypatch.setenv("LOCALCI_GIT_MIRRORS", "0")
    assert not git_mirrors_enabled()
    monkeypatch.delenv("LOCALCI_GIT_MIRRORS")
    assert not git_mirrors_enabled({"git_mirrors": False})
    monkeypatch.setenv("LOCALCI_GIT_MIRRORS", "yes")
    assert git_mirrors_enabled({"git_mirrors": False})


async def test_first_run_creates_mirror_second_run_reuses_it(tmp_path):
    origin, shas = make_origin(tmp_path, {"feature": {"delta.txt": b"delta\n"}})
    data = tmp_path / "data"
    base, head = shas["base"], shas["feature"]
    remote = _origin_url(origin)

    await ensure_mirror(
        git_shell,
        data_root=data,
        repo="acme/widget",
        head=head,
        base=base,
        git_env={},
        remote_url=remote,
    )
    mirror = mirror_path(data, "acme/widget")
    assert mirror.is_dir()
    await ensure_mirror(
        git_shell,
        data_root=data,
        repo="acme/widget",
        head=head,
        base=base,
        git_env={},
        remote_url=remote,
    )
    code, listed = await git_command(mirror, "for-each-ref", "--format=%(objectname)", "refs/heads")
    assert code == 0
    assert head in listed and base in listed


async def test_checkout_isolation_does_not_mutate_mirror(tmp_path):
    origin, shas = make_origin(tmp_path)
    data = tmp_path / "data"
    checkout = tmp_path / "work" / "checkout"
    base, head = shas["base"], shas["base"]
    remote = _origin_url(origin)

    await checkout_from_mirror(
        git_shell,
        data_root=data,
        repo="acme/widget",
        head=head,
        base=base,
        checkout=checkout,
        git_env={},
        remote_url=remote,
    )
    mirror = mirror_path(data, "acme/widget")
    _, before = await git_command(mirror, "rev-parse", "HEAD")
    (checkout / "scratch.txt").write_text("changed in run\n")
    await git_command(checkout, "add", "scratch.txt")
    await git_command(checkout, "commit", "-m", "run-local")
    _, after = await git_command(mirror, "rev-parse", "HEAD")
    assert before.strip() == after.strip()
    assert not (mirror / "scratch.txt").exists()


async def test_concurrent_sync_for_same_repo_serializes(tmp_path):
    origin, shas = make_origin(tmp_path)
    data = tmp_path / "data"
    base, head = shas["base"], shas["base"]
    remote = _origin_url(origin)
    active = 0
    peak = 0
    lock = asyncio.Lock()

    async def counting_command(*args, **kwargs):
        nonlocal active, peak
        async with lock:
            active += 1
            peak = max(peak, active)
        try:
            await asyncio.sleep(0.05)
            return await git_shell(*args, **kwargs)
        finally:
            async with lock:
                active -= 1

    await asyncio.gather(
        ensure_mirror(
            counting_command,
            data_root=data,
            repo="acme/widget",
            head=head,
            base=base,
            git_env={},
            remote_url=remote,
        ),
        ensure_mirror(
            counting_command,
            data_root=data,
            repo="acme/widget",
            head=head,
            base=base,
            git_env={},
            remote_url=remote,
        ),
    )
    assert peak == 1


def test_scrub_mirror_credentials_removes_extraheader(tmp_path):
    origin, _shas = make_origin(tmp_path)
    data = tmp_path / "data"
    mirror = mirror_path(data, "acme/widget")
    subprocess.run(
        ["git", "clone", "--mirror", str(origin), str(mirror)],
        env={**os.environ, **GIT_ENV},
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "config",
            "http.https://github.com/.extraheader",
            "AUTHORIZATION: basic secret-token",
        ],
        cwd=mirror,
        env={**os.environ, **GIT_ENV},
        check=True,
    )
    asyncio.run(scrub_mirror_credentials(git_shell, mirror))
    config = (mirror / "config").read_text()
    assert "extraheader" not in config.lower()
    assert "secret-token" not in config


async def test_corrupt_mirror_is_recreated(tmp_path):
    origin, shas = make_origin(tmp_path, {"feature": {"x": b"y\n"}})
    data = tmp_path / "data"
    mirror = mirror_path(data, "acme/widget")
    mirror.mkdir(parents=True)
    (mirror / "HEAD").write_text("ref: refs/heads/main\n")
    (mirror / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    base, head = shas["base"], shas["feature"]
    remote = _origin_url(origin)

    await ensure_mirror(
        git_shell,
        data_root=data,
        repo="acme/widget",
        head=head,
        base=base,
        git_env={},
        remote_url=remote,
    )
    code, _out = await git_command(mirror, "cat-file", "-e", head)
    assert code == 0


async def test_runner_execute_uses_mirror_checkout(tmp_path):
    origin, shas = make_origin(tmp_path)
    data = tmp_path / "data"
    token = tmp_path / "token"
    token.write_text("fixture")
    store = Store(data / "db")
    runner = Runner(store, GitHub(token), data, lambda *_: {})
    calls = []

    async def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("git", "clone") and str(args[-2]).startswith("https://"):
            args = (*args[:-2], str(origin), args[-1])
        if args[0] == "git":
            return await git_shell(*args[1:], **kwargs)
        if args[:2] == ("git", "show"):
            return 0, "{}"
        if "act" in args:
            runner.completed_jobs = 1
            return 0, ""
        return 0, ""

    runner.command = command
    runner.cleanup = AsyncMock()
    sha = shas["base"]
    rid = store.enqueue(
        "acme/widget",
        pr(head=sha, base=sha),
        {"workflows": [".github/workflows/ci.yml"]},
    )
    await runner.execute(store.rows("SELECT * FROM runs WHERE id=?", (rid,))[0])
    assert any(args[:3] == ("git", "clone", "--mirror") for args in calls)
    assert any(args[:3] == ("git", "clone", "--local") for args in calls)
    assert not any(
        args[:2] == ("git", "clone") and "--no-checkout" in args and str(args[-2]).startswith("https://")
        for args in calls
    )
