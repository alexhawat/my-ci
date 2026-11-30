"""Validate in-app redirect targets (path-only, same origin)."""

from __future__ import annotations


def safe_redirect_path(target: str | None, *, default: str = "/") -> str:
    if not target:
        return default
    path = target.strip()
    if not path.startswith("/") or path.startswith("//") or path.startswith("/\\"):
        return default
    if "://" in path or path.startswith("/@"):
        return default
    if len(path) > 500:
        return default
    return path
