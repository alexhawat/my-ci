"""Versioned credential keys shared by startup and read-only snapshot checks."""

import base64
import os
import sqlite3
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


def read_key(path: Path, *, private: bool = False) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (private and info.st_mode & 0o077):
            raise ValueError("Expected a private regular key file")
        key = stream.read(46).strip()
        if (
            info.st_size > 45
            or len(key) != 44
            or base64.urlsafe_b64encode(base64.urlsafe_b64decode(key)) != key
        ):
            raise ValueError("Expected a Fernet key")
        return key


def derive(master: bytes, label: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"localci/v1/" + label).derive(
        base64.urlsafe_b64decode(master)
    )


def cipher(master: bytes) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(derive(master, b"credentials")))


def check_credentials(db: sqlite3.Connection, master: bytes, *, migrate: bool = False) -> None:
    """Rewrap legacy rows only during startup's IMMEDIATE transaction.

    A check value binds even an empty migrated database to its master key.
    Backup verification also supports pre-upgrade databases without secrets.
    """
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    current = cipher(master)
    if "credential_key" in tables:
        checks = db.execute("SELECT proof FROM credential_key").fetchall()
        if len(checks) != 1 or current.decrypt(checks[0][0]) != b"localci/v1":
            raise InvalidToken
        if not migrate:
            for (value,) in db.execute("SELECT ciphertext FROM secrets"):
                current.decrypt(value)
        return
    if "secrets" in tables:
        legacy = Fernet(master)
        for repo, name, value in db.execute("SELECT repo,name,ciphertext FROM secrets").fetchall():
            plain = legacy.decrypt(value)
            if migrate:
                wrapped = current.encrypt(plain).decode()
                if current.decrypt(wrapped) != plain:
                    raise InvalidToken
                db.execute("UPDATE secrets SET ciphertext=? WHERE repo=? AND name=?", (wrapped, repo, name))
    if migrate:
        db.execute("CREATE TABLE credential_key(proof BLOB NOT NULL)")
        db.execute("INSERT INTO credential_key VALUES (?)", (current.encrypt(b"localci/v1"),))
