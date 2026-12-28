"""Persistent per-repository bare mirrors under the data directory.

Run checkouts clone from a local mirror with ``git clone --local`` so each run keeps an
isolated working tree while network fetches amortize across runs.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import re
import shutil
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path

_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class MirrorSyncError(RuntimeError):
    """Updating the shared bare mirror failed after any recovery attempt."""


Command = Callable[..., Awaitable[tuple[int, str]]]

_async_locks: dict[str, asyncio.Lock] = {}
_async_locks_guard = threading.Lock()


def git_mirrors_enabled(execution: dict | None = None) -> bool:
    """Whether bare mirrors are used for PR checkouts (on by default)."""
    env = os.environ.get("LOCALCI_GIT_MIRRORS", "").strip().lower()
    if env in ("0", "false", "no", "off"):
        return False
    if env in ("1", "true", "yes", "on"):
        return True
    if execution and execution.get("git_mirrors") is False:
        return False
    return True


def github_remote_url(repo: str) -> str:
    if not _REPO.fullmatch(repo):
        raise ValueError(f"invalid repository name {repo!r}")
    return f"https://github.com/{repo}.git"


def mirror_path(data_root: Path, repo: str) -> Path:
    """Bare mirror location: ``<data_root>/mirrors/<owner>/<repo>.git``."""
    if not _REPO.fullmatch(repo):
        raise ValueError(f"invalid repository name {repo!r}")
    owner, name = repo.split("/", 1)
    path = (data_root / "mirrors" / owner / f"{name}.git").resolve()
    base = (data_root / "mirrors").resolve()
    if base not in path.parents:
        raise ValueError(f"mirror path escapes data root for {repo!r}")
    return path


def _async_lock(repo: str) -> asyncio.Lock:
    with _async_locks_guard:
        if repo not in _async_locks:
            _async_locks[repo] = asyncio.Lock()
        return _async_locks[repo]


async def scrub_mirror_credentials(command: Command, mirror: Path) -> None:
    """Remove auth material that must never persist in the shared mirror."""
    await command(
        "git",
        "config",
        "--unset-all",
        "http.https://github.com/.extraheader",
        cwd=mirror,
        check=False,
        quiet=True,
    )
    code, url = await command(
        "git",
        "config",
        "remote.origin.url",
        cwd=mirror,
        capture=True,
        check=False,
        quiet=True,
    )
    if code == 0 and ("@" in url or "x-access-token" in url):
        owner_repo = mirror.name.removesuffix(".git")
        parent_owner = mirror.parent.name
        await command(
            "git",
            "remote",
            "set-url",
            "origin",
            github_remote_url(f"{parent_owner}/{owner_repo}"),
            cwd=mirror,
            check=True,
        )


async def _sync_mirror(
    command: Command,
    *,
    mirror: Path,
    remote_url: str,
    head: str,
    base: str,
    git_env: dict,
) -> None:
    if not _SHA.fullmatch(head) or not _SHA.fullmatch(base):
        raise ValueError("commit SHAs must be 40 lowercase hex digits")
    if (mirror / "HEAD").exists():
        code, _ = await command(
            "git",
            "fetch",
            "--prune",
            "origin",
            cwd=mirror,
            env=git_env,
            max_seconds=300,
            check=False,
        )
        if code != 0:
            raise MirrorSyncError("mirror fetch --prune failed")
        for sha in (head, base):
            code, _ = await command(
                "git",
                "fetch",
                "origin",
                sha,
                cwd=mirror,
                env=git_env,
                max_seconds=300,
                check=False,
            )
            if code != 0:
                raise MirrorSyncError(f"mirror fetch of {sha[:7]} failed")
    else:
        if mirror.exists():
            shutil.rmtree(mirror, ignore_errors=True)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        code, _ = await command(
            "git",
            "clone",
            "--mirror",
            "--",
            remote_url,
            str(mirror),
            env=git_env,
            max_seconds=600,
            check=False,
        )
        if code != 0:
            raise MirrorSyncError("initial mirror clone failed")
        for sha in (head, base):
            code, _ = await command(
                "git",
                "fetch",
                "origin",
                sha,
                cwd=mirror,
                env=git_env,
                max_seconds=300,
                check=False,
            )
            if code != 0:
                raise MirrorSyncError(f"mirror fetch of {sha[:7]} failed after clone")
    await scrub_mirror_credentials(command, mirror)


def _enter_file_lock(mirror: Path):
    mirror.parent.mkdir(parents=True, exist_ok=True)
    lock_path = mirror.parent / f".{mirror.name}.lock"
    handle = lock_path.open("a+")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _exit_file_lock(handle) -> None:
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


async def ensure_mirror(
    command: Command,
    *,
    data_root: Path,
    repo: str,
    head: str,
    base: str,
    git_env: dict,
    remote_url: Callable[[str], str] | None = None,
) -> Path:
    """Update or create the bare mirror for ``repo`` and return its path."""
    remote = (remote_url or github_remote_url)(repo)
    mirror = mirror_path(data_root, repo)

    async def locked_sync() -> None:
        handle = await asyncio.to_thread(_enter_file_lock, mirror)
        try:
            await _sync_mirror(
                command,
                mirror=mirror,
                remote_url=remote,
                head=head,
                base=base,
                git_env=git_env,
            )
        finally:
            await asyncio.to_thread(_exit_file_lock, handle)

    async with _async_lock(repo):
        try:
            await locked_sync()
        except MirrorSyncError:
            if mirror.exists():
                shutil.rmtree(mirror, ignore_errors=True)
            await locked_sync()
    return mirror


async def checkout_from_mirror(
    command: Command,
    *,
    data_root: Path,
    repo: str,
    head: str,
    base: str,
    checkout: Path,
    git_env: dict,
    remote_url: Callable[[str], str] | None = None,
) -> None:
    """Populate ``checkout`` from the shared mirror (isolated ``git clone --local``)."""
    mirror = await ensure_mirror(
        command,
        data_root=data_root,
        repo=repo,
        head=head,
        base=base,
        git_env=git_env,
        remote_url=remote_url,
    )
    if checkout.exists():
        shutil.rmtree(checkout, ignore_errors=True)
    await command(
        "git",
        "clone",
        "--local",
        "--no-checkout",
        "--",
        str(mirror),
        str(checkout),
        max_seconds=600,
    )
    await command("git", "checkout", "--detach", base, cwd=checkout)


async def checkout_from_network(
    command: Command,
    *,
    repo: str,
    head: str,
    base: str,
    checkout: Path,
    git_env: dict,
    remote_url: Callable[[str], str] | None = None,
) -> None:
    """Legacy full-network ``git clone --no-checkout`` path."""
    remote = (remote_url or github_remote_url)(repo)
    if checkout.exists():
        shutil.rmtree(checkout, ignore_errors=True)
    await command(
        "git",
        "clone",
        "--no-checkout",
        "--",
        remote,
        str(checkout),
        env=git_env,
        max_seconds=600,
    )
    for sha in (head, base):
        await command("git", "fetch", "origin", sha, cwd=checkout, env=git_env, max_seconds=300)
    await command("git", "checkout", "--detach", base, cwd=checkout)
