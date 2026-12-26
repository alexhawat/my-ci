"""One-shot Compose volume migration. Run before either service, without networking."""

import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet

DASHBOARD = 10002
EDITOR_GROUP = 10001


def provision(path: Path, *, directory: bool = False):
    # Reject unexpected entries rather than changing the target of an untrusted
    # symlink or hard link. Never walk worker checkouts.
    info = path.lstat()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"Expected directory at {path}")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError(f"Expected private file at {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not os.path.samestat(info, os.fstat(fd)):
            raise RuntimeError(f"Entry changed at {path}")
        os.fchown(fd, DASHBOARD, EDITOR_GROUP)
        os.fchmod(fd, 0o700 if directory else 0o600)
    finally:
        os.close(fd)


def share_outputs(folder: Path):
    """Make private worker output readable and removable by the dashboard."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for _, _, files, parent in os.fwalk(folder, follow_symlinks=False):
        for name in files:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                os.chown(name, DASHBOARD, EDITOR_GROUP, dir_fd=parent, follow_symlinks=False)
        os.fchown(parent, DASHBOARD, EDITOR_GROUP)


def initialize(root: Path, source: Path, token: Path):
    # The host credential remains 0600. The private copy lives outside /data
    # and backups. It is refreshed by Compose up, including on self-update.
    data = source.read_bytes()
    temporary = token.with_suffix(".new")
    temporary.unlink(missing_ok=True)
    with temporary.open("xb") as stream:
        stream.write(data)
    provision(temporary)
    temporary.replace(token)

    migration = root.stat().st_uid != DASHBOARD
    for name in ("logs", "service-logs", "artifacts", "backups"):
        folder = root / name
        folder.mkdir(exist_ok=True)
        provision(folder, directory=True)
        # SIGKILL may have interrupted a previous run before its final handoff.
        if migration or name == "artifacts":
            share_outputs(folder)
    provision(root, directory=True)
    for log in (root / "service-logs").glob("*.log*"):
        provision(log)
    database = root / "localci.db"
    key = root / "encryption.key"
    if not os.path.lexists(key):
        if database.exists() and database.stat().st_size:
            raise RuntimeError("Restore the missing encryption.key before restarting")
        with key.open("xb") as stream:
            stream.write(Fernet.generate_key())
    provision(key)
    Fernet(key.read_bytes())
    # SQLite copies the database owner's UID and mode to WAL/SHM even if
    # the first connection is made by the root executor.
    for file in (database, root / "localci.db.writer.lock"):
        if not os.path.lexists(file):
            file.touch(exist_ok=False)
        provision(file)
    for name in ("localci.db-wal", "localci.db-shm", "localci.db-journal"):
        path = root / name
        if os.path.lexists(path):
            provision(path)


if __name__ == "__main__":
    os.umask(0o077)
    initialize(Path("/data"), Path("/run/secrets/github-token"), Path("/dashboard/github-token"))
