"""Private `.env` writes with restrictive permissions."""

from __future__ import annotations

import os
from pathlib import Path


def write_private_env_file(path: Path, content: str) -> None:
    """Write ``.env`` with umask 077 and mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        path.write_text(content, encoding="utf-8")
        path.chmod(0o600)
    finally:
        os.umask(old_umask)
