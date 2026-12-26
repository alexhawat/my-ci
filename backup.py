"""Create a consistent private backup of settings, queue, and encrypted credentials."""

import argparse
import contextlib
import errno
import fcntl
import io
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken


def snapshot_database(database: Path, target: Path) -> None:
    """Copy a consistent snapshot of the live database without ever writing to it.

    The connection is read-only and nothing here migrates the schema, so a newer
    release's tool can take a pre-upgrade backup of an older database. A WAL-mode
    database is read through its WAL, so committed changes not yet checkpointed into
    the main file are included.
    """
    uri = f"file:{quote(str(database.absolute()))}?mode=ro"
    source = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()


def validate(root: Path) -> bytes:
    from localci.key_backups import check_credentials, read_key

    master = read_key(root / "encryption.key")
    uri = (root / "localci.db").absolute().as_uri() + "?immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid database")
        check_credentials(db, master)
    return master


def unpack(data: bytes, target: Path) -> bytes:
    expected = {"localci.db", "encryption.key"}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if member.name not in expected or not member.isfile() or not member.size:
                raise ValueError("Unexpected archive member")
            expected.remove(member.name)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("Missing archive member")
            with (
                source,
                os.fdopen(
                    os.open(target / member.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
                ) as stream,
            ):
                shutil.copyfileobj(source, stream)
                stream.flush()
                os.fsync(stream.fileno())
    if expected:
        raise ValueError("Incomplete backup")
    return validate(target)


def restore(archive: Path, destination: Path, key_file: Path | None, *, trusted_legacy: bool = False) -> Path:
    from localci.key_backups import read_key

    if os.path.lexists(destination):
        raise ValueError("Restore requires a new directory")
    data = archive.read_bytes()
    if not trusted_legacy:
        if key_file is None:
            raise ValueError("Missing backup key")
        data = Fernet(read_key(key_file, private=True)).decrypt(data)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        unpack(data, Path(tmp))
        Path(tmp).rename(destination)
    return destination


def create_backup(root: Path, key_file: Path, destination: Path | None = None, keep: int = 7) -> Path:
    from localci.key_backups import read_key

    database = root / "localci.db"
    key = root / "encryption.key"
    for required in (database, key):
        if not required.is_file() or required.is_symlink():
            raise RuntimeError(f"Missing or invalid {required.name}; no backup was created")
    destination = destination or root / "backups"
    if (
        keep < 1
        or key_file.resolve().is_relative_to(root.resolve())
        or key_file.resolve().is_relative_to(destination.resolve())
    ):
        raise ValueError("Use positive retention and a separate external key file")
    external = read_key(key_file, private=True)
    master = read_key(key)
    if external == master:
        raise ValueError("Use an independent backup key")
    cipher = Fernet(external)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Serialize snapshot order, authentication, publication and pruning
        # across processes. Existing encrypted history pins the backup key.
        fcntl.flock(directory, fcntl.LOCK_EX)
        for stale in destination.glob(".localci-*.partial"):
            if not re.fullmatch(
                r"\.localci-[0-9]{8}T(?:[0-9]{6}Z\.tar\.gz|[0-9]{12}Z\.tar\.gz\.fernet)\.[a-z0-9_]{8}\.partial",
                stale.name,
            ):
                continue
            with contextlib.suppress(OSError):
                if time.time() - stale.lstat().st_mtime > 3600:
                    stale.unlink()
        path = destination / f"localci-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.tar.gz.fernet"
        previous = sorted(
            p
            for p in destination.iterdir()
            if re.fullmatch(r"localci-[0-9]{8}T[0-9]{12}Z\.tar\.gz\.fernet", p.name)
        )
        if previous and previous[-1] >= path:
            raise RuntimeError("Backup already exists or clock moved backwards")
        for prior in previous:
            if prior.is_symlink() or not prior.is_file():
                raise ValueError("Unexpected backup entry")
            with tempfile.TemporaryDirectory() as check:
                if unpack(cipher.decrypt(prior.read_bytes()), Path(check)) != master:
                    raise ValueError("Use a separate destination per installation")
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "localci.db"
            snapshot_database(database, snapshot)
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz", dereference=True) as archive:
                archive.add(snapshot, arcname="localci.db")
                archive.add(key, arcname="encryption.key")
            fd, name = tempfile.mkstemp(dir=destination, prefix=f".{path.name}.", suffix=".partial")
            partial = Path(name)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(cipher.encrypt(data.getvalue()))
                    file.flush()
                    os.fsync(file.fileno())
                with tempfile.TemporaryDirectory() as check:
                    if unpack(cipher.decrypt(partial.read_bytes()), Path(check)) != master:
                        raise ValueError("Master key changed")
                try:
                    os.link(partial, path)
                except OSError as exc:
                    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                        raise
                    raise RuntimeError("Publication requires hard links and a unique filename") from exc
                os.fsync(directory)
            finally:
                partial.unlink(missing_ok=True)
        for obsolete in (previous + [path])[:-keep]:
            obsolete.unlink()
        os.fsync(directory)
        return path
    finally:
        os.close(directory)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", type=Path, help="Private external Fernet key file")
    parser.add_argument("--destination", type=Path, help="Archive directory or new restore directory")
    parser.add_argument("--keep", type=int, default=7, help="Encrypted backups to retain (default 7)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--restore", type=Path, metavar="ARCHIVE")
    group.add_argument(
        "--restore-trusted-legacy",
        type=Path,
        metavar="ARCHIVE",
        help="Only for trusted, unauthenticated pre-upgrade tar.gz files",
    )
    args = parser.parse_args()
    if not args.key_file and not args.restore_trusted_legacy:
        parser.error("--key-file is required")
    try:
        if args.restore or args.restore_trusted_legacy:
            if not args.destination:
                parser.error("--destination is required for restoration")
            path = restore(
                args.restore or args.restore_trusted_legacy,
                args.destination,
                args.key_file,
                trusted_legacy=bool(args.restore_trusted_legacy),
            )
        else:
            path = create_backup(
                Path(os.environ.get("LOCALCI_DATA", "/data")), args.key_file, args.destination, args.keep
            )
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, InvalidToken, sqlite3.Error, tarfile.TarError, EOFError):
        print(
            "Backup or restore failed. Check keys, permissions, storage and archive integrity.",
            file=sys.stderr,
        )
        return 1
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
