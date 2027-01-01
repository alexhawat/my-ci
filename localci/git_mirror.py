"""Persistent per-repository bare mirrors under the data directory.

Run checkouts clone from a local mirror with ``git clone --local`` so each run keeps an
isolated working tree while network fetches amortize across runs. A mirror holds branches
and tags, as a normal clone does, not GitHub's ``refs/pull/*`` of every past pull request.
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
from weakref import WeakKeyDictionary

_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
# Repacking must end before the repository's lock is released: a run may clone next.
FOREGROUND_GC = ("-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false")


class MirrorSyncError(RuntimeError):
    """Updating the shared bare mirror failed after any recovery attempt."""


Command = Callable[..., Awaitable[tuple[int, str]]]

# Per event loop: an asyncio.Lock belongs to the loop that first waited on it.
_async_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = WeakKeyDictionary()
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
        locks = _async_locks.setdefault(asyncio.get_running_loop(), {})
        return locks.setdefault(repo, asyncio.Lock())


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
            *FOREGROUND_GC,
            "fetch",
            "--prune",
            "origin",
            "+refs/heads/*:refs/heads/*",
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
                *FOREGROUND_GC,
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
            await _remove_tree(mirror)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        code, _ = await command(
            "git",
            "clone",
            "--bare",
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
                *FOREGROUND_GC,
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


async def _remove_tree(path: Path) -> None:
    """Finish deletion before cancellation can release a lock or reuse a checkout."""
    worker = asyncio.get_running_loop().run_in_executor(None, shutil.rmtree, path)
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        while not worker.done():
            try:
                await asyncio.wait({worker})
            except asyncio.CancelledError:
                continue
        raise cancelled from worker.exception()


def _open_lock(mirror: Path):
    mirror.parent.mkdir(parents=True, exist_ok=True)
    return (mirror.parent / f".{mirror.name}.lock").open("a+")


async def ensure_mirror(
    command: Command,
    *,
    data_root: Path,
    repo: str,
    head: str,
    base: str,
    git_env: dict,
    remote_url: Callable[[str], str] | None = None,
    use: Callable[[Path], Awaitable[None]] | None = None,
) -> Path:
    """Update or create the bare mirror for ``repo`` and return its path.

    ``use`` runs before the lock is released, so no other run changes the mirror meanwhile.
    """
    remote = (remote_url or github_remote_url)(repo)
    mirror = mirror_path(data_root, repo)

    async def sync() -> None:
        await _sync_mirror(command, mirror=mirror, remote_url=remote, head=head, base=base, git_env=git_env)

    async with _async_lock(repo):
        with await asyncio.to_thread(_open_lock, mirror) as handle:
            # Never occupy an executor thread waiting for another process.
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            try:
                await sync()
            except MirrorSyncError:
                if mirror.exists():
                    await _remove_tree(mirror)
                await sync()
            if use:
                await use(mirror)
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

    async def clone(mirror: Path) -> None:
        if checkout.exists():
            await _remove_tree(checkout)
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

    await ensure_mirror(
        command,
        data_root=data_root,
        repo=repo,
        head=head,
        base=base,
        git_env=git_env,
        remote_url=remote_url,
        use=clone,
    )
    # act reads GITHUB_REPOSITORY from this URL; the clone left the mirror's path in it.
    await command("git", "remote", "set-url", "origin", github_remote_url(repo), cwd=checkout)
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
        await _remove_tree(checkout)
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
