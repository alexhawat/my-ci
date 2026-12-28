"""Opt-in per-repository persistent dependency caches for CI job containers.

Caches live under ``<LOCALCI_DATA>/caches/<repo_slug>/`` with separate
``trusted`` and ``untrusted`` tiers. The worker bind-mounts the active tier
into the nested Docker environment; ``act`` serves ``actions/cache`` from a
persistent directory on that mount while tool-specific directories reuse
downloads across runs via ``--container-options`` volume mounts and env vars.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO_NAME = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_TIER = frozenset({"trusted", "untrusted"})
# Must match container bind targets below.
_CACHE_PREFIX = "/localci/cache"
_ACTIONS_CACHE_PORT = 34568
_ECOSYSTEM_DIRS = ("actions", "uv", "pip", "npm", "pnpm", "playwright", "go/mod", "go/build")


def validate_repo_name(name: str) -> str:
    """Reject path traversal and malformed repository slugs."""
    if not isinstance(name, str) or not _REPO_NAME.fullmatch(name):
        raise ValueError("Expected a repository name like owner/repo")
    if any(part in {"", ".", ".."} for part in name.split("/")):
        raise ValueError("Invalid repository name")
    return name


def repo_slug(name: str) -> str:
    """Filesystem-safe slug scoped to one repository (never shared across repos)."""
    validate_repo_name(name)
    return name.replace("/", "__")


def cache_tier(pr: dict, repo: str) -> str:
    """``trusted`` for same-repository PRs; ``untrusted`` for fork heads."""
    validate_repo_name(repo)
    head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    return "trusted" if head_repo == repo else "untrusted"


def tier_root(data_root: Path, repo: str, tier: str) -> Path:
    validate_repo_name(repo)
    if tier not in _TIER:
        raise ValueError(f"Unknown cache tier {tier!r}")
    root = data_root.resolve() / "caches" / repo_slug(repo) / tier
    # Guard against symlink tricks: resolved path must stay under caches/.
    base = (data_root.resolve() / "caches").resolve()
    if root != base and base not in root.parents:
        raise ValueError("Cache path escapes the data directory")
    return root


def ensure_tier_directories(data_root: Path, repo: str, tier: str) -> Path:
    root = tier_root(data_root, repo, tier)
    for relative in _ECOSYSTEM_DIRS:
        (root / relative).mkdir(parents=True, exist_ok=True)
    return root


def directory_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for entry in path.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    return total


def repo_cache_size(data_root: Path, repo: str) -> int:
    validate_repo_name(repo)
    base = data_root.resolve() / "caches" / repo_slug(repo)
    return directory_size(base)


def purge_repo_cache(data_root: Path, repo: str) -> int:
    """Remove all cache data for one repository; returns bytes removed."""
    validate_repo_name(repo)
    base = data_root.resolve() / "caches" / repo_slug(repo)
    caches = (data_root.resolve() / "caches").resolve()
    if base != caches and caches not in base.parents:
        raise ValueError("Cache path escapes the data directory")
    if not base.exists():
        return 0
    size = directory_size(base)
    shutil.rmtree(base)
    return size


@dataclass(frozen=True)
class DependencyCacheWiring:
    tier: str
    worker_volumes: tuple[str, ...]
    act_args: tuple[str, ...]
    container_options: str


def _job_volume_option(container_path: str, *, read_only: bool = False) -> str:
    """Volume source is the same path on the CI worker (already bind-mounted there)."""
    mode = "ro" if read_only else "rw"
    return f"--volume {container_path}:{container_path}:{mode}"


def _container_env_options() -> str:
    return " ".join(
        [
            "-e UV_CACHE_DIR=/localci/cache/uv",
            "-e PIP_CACHE_DIR=/localci/cache/pip",
            "-e npm_config_cache=/localci/cache/npm",
            "-e PNPM_STORE_DIR=/localci/cache/pnpm",
            "-e PLAYWRIGHT_BROWSERS_PATH=/localci/cache/playwright",
            "-e GOMODCACHE=/localci/cache/go/mod",
            "-e GOCACHE=/localci/cache/go/build",
            "-e XDG_CACHE_HOME=/localci/cache",
        ]
    )


def wiring_for_run(
    data_root: Path, repo: str, pr: dict, *, enabled: bool
) -> DependencyCacheWiring | None:
    if not enabled:
        return None
    tier = cache_tier(pr, repo)
    root = ensure_tier_directories(data_root, repo, tier)
    worker_volumes: list[str] = []
    container_bits: list[str] = []
    mount_map = {
        "actions": f"{_CACHE_PREFIX}/actions",
        "uv": f"{_CACHE_PREFIX}/uv",
        "pip": f"{_CACHE_PREFIX}/pip",
        "npm": f"{_CACHE_PREFIX}/npm",
        "pnpm": f"{_CACHE_PREFIX}/pnpm",
        "playwright": f"{_CACHE_PREFIX}/playwright",
        "go/mod": f"{_CACHE_PREFIX}/go/mod",
        "go/build": f"{_CACHE_PREFIX}/go/build",
    }
    for relative, container_path in mount_map.items():
        host = root / relative
        host.mkdir(parents=True, exist_ok=True)
        worker_volumes.extend(("-v", f"{host}:{container_path}"))
        container_bits.append(_job_volume_option(container_path))
    container_bits.append(_container_env_options())
    act_args = (
        "--cache-server-path",
        f"{_CACHE_PREFIX}/actions",
        "--cache-server-addr",
        "0.0.0.0",
        "--cache-server-port",
        str(_ACTIONS_CACHE_PORT),
    )
    return DependencyCacheWiring(
        tier=tier,
        worker_volumes=tuple(worker_volumes),
        act_args=tuple(act_args),
        container_options=" ".join(container_bits),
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