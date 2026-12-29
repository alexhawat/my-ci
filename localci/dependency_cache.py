"""Opt-in per-repository persistent dependency caches for CI job containers.

Caches live under ``<LOCALCI_DATA>/caches/<repo_slug>/`` with separate
``trusted`` and ``untrusted`` tiers. The worker bind-mounts the active tier
into the nested Docker environment; ``act`` serves ``actions/cache`` from a
persistent directory on that mount while tool-specific directories reuse
downloads across runs via ``--container-options`` volume mounts and ``act --env``.

CI jobs write the caches as other users than the dashboard's, so only the worker
service removes them; the dashboard records a request that the worker carries out.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

_REPO_NAME = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_TIER = frozenset({"trusted", "untrusted"})
# Must match container bind targets below.
_CACHE_PREFIX = "/localci/cache"
_ACTIONS_CACHE_PORT = 34568
# act's own store: served to jobs over HTTP, never mounted into them.
_ACTIONS_DIR = "actions"
# Mounted into every job, and the variable that points each tool there.
_TOOL_DIRS = {
    "uv": "UV_CACHE_DIR",
    "pip": "PIP_CACHE_DIR",
    "npm": "npm_config_cache",
    "pnpm": "npm_config_store_dir",
    "playwright": "PLAYWRIGHT_BROWSERS_PATH",
    "go/mod": "GOMODCACHE",
    "go/build": "GOCACHE",
}
_IN_CONTAINER = Path("/.dockerenv")
_PURGE_KEY = "dependency_cache_purge:"


def validate_repo_name(name: str) -> str:
    """Reject path traversal and malformed repository slugs."""
    if not isinstance(name, str) or not _REPO_NAME.fullmatch(name):
        raise ValueError("Expected a repository name like owner/repo")
    if any(part in {"", ".", ".."} for part in name.split("/")):
        raise ValueError("Invalid repository name")
    return name


def repo_slug(name: str) -> str:
    """Filesystem-safe slug scoped to one repository (never shared across repos)."""
    # Hash the complete name, including its separator. Legacy owner__repo paths
    # are ambiguous and cannot safely be reused or purged for either owner.
    return "v2-" + hashlib.sha256(validate_repo_name(name).encode("ascii")).hexdigest()


def _cache_path(parent: Path, *parts: str) -> Path:
    """Never follow a link at a cache root, tier or Docker mount point."""
    for part in parts:
        parent = parent / part
        if parent.is_symlink():
            raise OSError(f"Refusing a symbolic link in the cache path: {parent}")
    return parent


def _repo_root(data_root: Path, repo: str) -> Path:
    return _cache_path(data_root.resolve(), "caches", repo_slug(repo))


def cache_tier(pr: dict, repo: str) -> str:
    """``trusted`` for same-repository PRs; ``untrusted`` for fork heads."""
    validate_repo_name(repo)
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    return "trusted" if head_repo == repo else "untrusted"


def tier_root(data_root: Path, repo: str, tier: str) -> Path:
    if tier not in _TIER:
        raise ValueError(f"Unknown cache tier {tier!r}")
    return _cache_path(_repo_root(data_root, repo), tier)


def ensure_tier_directories(data_root: Path, repo: str, tier: str) -> Path:
    root = tier_root(data_root, repo, tier)
    _cache_path(root, _ACTIONS_DIR).mkdir(parents=True, exist_ok=True)
    for relative in _TOOL_DIRS:
        folder = _cache_path(root, *Path(relative).parts)
        folder.mkdir(parents=True, exist_ok=True)
        # Job images run as their own users. The data directory itself is private.
        folder.chmod(0o777)
    return root


async def docker_host_path(command: Callable[..., Awaitable[tuple[int, str]]], path: Path) -> Path | None:
    """``path`` as the Docker daemon sees it, or ``None`` when that cannot be told.

    The worker service is itself a container with the data directory on a volume, and the
    daemon resolves ``-v`` sources on the host: the same path there is another directory.
    """
    path = path.resolve()
    if not _IN_CONTAINER.exists():
        return path
    code, output = await command(
        "docker",
        "inspect",
        "--format",
        "{{json .Mounts}}",
        os.environ.get("HOSTNAME", ""),
        capture=True,
        check=False,
        quiet=True,
    )
    try:
        mounts = [(Path(m["Destination"]), Path(m["Source"])) for m in json.loads(output)] if not code else []
    except (ValueError, KeyError, TypeError):
        return None
    holding = [mount for mount in mounts if path.is_relative_to(mount[0])]
    if not holding:
        return None
    destination, source = max(holding, key=lambda mount: len(mount[0].parts))
    return source / path.relative_to(destination)


def directory_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for entry in path.rglob("*"):
        try:
            info = entry.lstat()  # Jobs write here: never follow their links.
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
    return total


def repo_cache_size(data_root: Path, repo: str) -> int:
    return directory_size(_repo_root(data_root, repo))


def purge_repo_cache(data_root: Path, repo: str) -> int:
    """Remove all cache data for one repository; returns bytes removed."""
    base = _repo_root(data_root, repo)
    if not base.exists():
        return 0
    # Out of the way first, so a run that starts now gets a new, whole tree.
    trash = base.parent / f".removed-{uuid.uuid4().hex}"
    base.rename(trash)
    size = directory_size(trash)
    shutil.rmtree(trash)
    return size


def request_purge(store, repo: str) -> None:
    validate_repo_name(repo)
    store.execute(
        "INSERT INTO settings(key,value) VALUES(?,'1') ON CONFLICT(key) DO NOTHING", (_PURGE_KEY + repo,)
    )


def purge_pending(store, repo: str) -> bool:
    return bool(store.rows("SELECT 1 FROM settings WHERE key=?", (_PURGE_KEY + repo,)))


def apply_purges(store, data_root: Path) -> dict[str, int]:
    """Clear the caches the dashboard asked to clear; a repository with a run in progress waits."""
    removed = {}
    for row in store.rows("SELECT key FROM settings WHERE substr(key,1,?)=?", (len(_PURGE_KEY), _PURGE_KEY)):
        repo = row["key"][len(_PURGE_KEY) :]
        if store.rows("SELECT 1 FROM runs WHERE repo=? AND state='running' LIMIT 1", (repo,)):
            continue
        removed[repo] = purge_repo_cache(data_root, repo)
        store.execute("DELETE FROM settings WHERE key=?", (row["key"],))
    return removed


@dataclass(frozen=True)
class DependencyCacheWiring:
    tier: str
    worker_volumes: tuple[str, ...]
    act_args: tuple[str, ...]
    container_options: str


def wiring_for_run(
    data_root: Path, repo: str, pr: dict, *, enabled: bool, host_root: Path | None = None
) -> DependencyCacheWiring | None:
    """``host_root`` is ``data_root`` as the Docker daemon sees it (see ``docker_host_path``)."""
    if not enabled:
        return None
    tier = cache_tier(pr, repo)
    root = ensure_tier_directories(data_root, repo, tier)
    host = (host_root or data_root.resolve()) / root.relative_to(data_root.resolve())
    worker_volumes: list[str] = []
    for relative in (_ACTIONS_DIR, *_TOOL_DIRS):
        worker_volumes += ["-v", f"{host / relative}:{_CACHE_PREFIX}/{relative}"]
    act_args = [
        "--cache-server-path",
        f"{_CACHE_PREFIX}/{_ACTIONS_DIR}",
        "--cache-server-addr",
        "127.0.0.1",  # Jobs share the worker's network.
        "--cache-server-port",
        str(_ACTIONS_CACHE_PORT),
    ]
    # Not ``-e`` container options: those replace act's own RUNNER_* variables.
    for relative, variable in _TOOL_DIRS.items():
        act_args += ["--env", f"{variable}={_CACHE_PREFIX}/{relative}"]
    return DependencyCacheWiring(
        tier=tier,
        worker_volumes=tuple(worker_volumes),
        act_args=tuple(act_args),
        # The source is the path in the CI worker, where the directory is already mounted.
        container_options=" ".join(
            f"--volume {_CACHE_PREFIX}/{relative}:{_CACHE_PREFIX}/{relative}" for relative in _TOOL_DIRS
        ),
    )


def merge_container_options(existing: str, wiring: DependencyCacheWiring | None) -> str:
    if wiring is None:
        return existing
    return f"{existing} {wiring.container_options}".strip()


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-repository CI dependency cache maintenance")
    parser.add_argument(
        "--data",
        default=os.environ.get("LOCALCI_DATA", "/data"),
        type=Path,
        help="my-ci data directory (default: LOCALCI_DATA or /data)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    size_cmd = sub.add_parser("size", help="Report total cache bytes for a repository")
    size_cmd.add_argument("repo", help="Repository name owner/repo")
    purge_cmd = sub.add_parser("purge", help="Delete all cache data for a repository")
    purge_cmd.add_argument("repo", help="Repository name owner/repo")
    args = parser.parse_args(argv)
    try:
        validate_repo_name(args.repo)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    data_root = args.data.resolve()
    if args.command == "size":
        print(repo_cache_size(data_root, args.repo))
        return 0
    if args.command == "purge":
        print(purge_repo_cache(data_root, args.repo))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
