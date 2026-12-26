"""Isolated pre-upgrade data, credential migration and archive recovery."""

import os
import sqlite3
import subprocess
import sys
import tarfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken

import backup
from localci.agent_tokens import AgentTokenStore, token_store_from_controller
from localci.controller import Controller
from localci.store import Store


@pytest.fixture
def legacy(tmp_path):
    root = tmp_path / "data"
    key = Fernet.generate_key()
    with closing(Store(root / "localci.db")) as db:
        (root / "encryption.key").write_bytes(key)
        for name in ("ONE", "TWO"):
            db.execute(
                "INSERT INTO secrets VALUES (?,?,?)",
                ("a/b", "review:" + name, Fernet(key).encrypt(b"fixture-only").decode()),
            )
        tokens = AgentTokenStore(db, key[:32])
        live, _ = tokens.create("active", ["read"])
        revoked, meta = tokens.create("disabled", ["read"])
        tokens.revoke(meta["id"])
        db.execute("UPDATE agent_tokens SET token_hash=replace(token_hash,'v1:', '')")
        db.execute("PRAGMA user_version=14")
    return root, key, live, revoked


def test_rekey_on_restart(legacy):
    root, key, live, revoked = legacy

    def restart(_):
        c = Controller(root)
        with closing(c.store):
            assert c.secrets("a/b", "review") == dict(ONE="fixture-only", TWO="fixture-only")
            tokens = token_store_from_controller(c)
            assert tokens.verify(revoked) is None
            assert tokens.verify(live)
            assert tokens.pepper != key[:32]
            return c.store.rows("SELECT ciphertext FROM secrets")

    with ThreadPoolExecutor(4) as pool:
        copies = list(pool.map(restart, range(4)))
    assert all(items == copies[0] for items in copies)
    with pytest.raises(InvalidToken):
        Fernet(key).decrypt(copies[0][0]["ciphertext"])
    with closing(Store(root / "localci.db")) as db:
        assert db.rows("SELECT token_hash FROM agent_tokens WHERE revoked_at IS NULL")[0][
            "token_hash"
        ].startswith("v1:")
        assert AgentTokenStore(db, key[:32]).verify(live) is None


def test_bad_row_rolls_back(legacy):
    root, key, *_ = legacy
    with closing(Store(root / "localci.db")) as db:
        db.execute("UPDATE secrets SET ciphertext='broken' WHERE name='review:TWO'")
        with pytest.raises(InvalidToken):
            Controller(root)
        assert (
            Fernet(key).decrypt(
                db.rows("SELECT ciphertext FROM secrets WHERE name='review:ONE'")[0]["ciphertext"]
            )
            == b"fixture-only"
        )


def cli(root, *args):
    return subprocess.run(
        [sys.executable, backup.__file__, *args],
        env={**os.environ, "LOCALCI_DATA": str(root)},
        capture_output=True,
        text=True,
    )


def test_no_plaintext_default(legacy):
    root, *_ = legacy
    assert cli(root).returncode
    assert not (root / "backups").exists()


@pytest.mark.parametrize("migrated", [False, True])
def test_restore_cli(legacy, tmp_path, migrated):
    root, key, live, revoked = legacy
    if migrated:
        c = Controller(root)
        assert token_store_from_controller(c).verify(live)
        c.store.close()
    external = tmp_path / "independent"
    external.write_bytes(Fernet.generate_key())
    external.chmod(0o600)
    result = cli(root, "--destination", tmp_path / "archives", "--key-file", external)
    assert result.returncode == 0, result.stderr
    archive = Path(result.stdout.strip())
    assert key not in archive.read_bytes()
    restored = tmp_path / "restored"
    args = ("--restore", archive, "--destination", restored, "--key-file", external)
    good = external.read_bytes()
    external.write_bytes(Fernet.generate_key())
    assert cli(root, *args).returncode and not restored.exists()
    external.write_bytes(good)
    result = cli(root, *args)
    assert result.returncode == 0, result.stderr
    assert not any(value in result.stdout + result.stderr for value in (live, key.decode(), good.decode()))
    for name in ("localci.db", "encryption.key"):
        assert (restored / name).stat().st_mode & 0o777 == 0o600
    c = Controller(restored)
    assert c.secrets("a/b", "review")["ONE"] == "fixture-only"
    tokens = token_store_from_controller(c)
    assert tokens.verify(live) and not tokens.verify(revoked)
    c.store.close()
    assert cli(root, *args).returncode


def test_legacy_restore_and_rollback(legacy, tmp_path):
    root, master, live, revoked = legacy
    old = tmp_path / "old.tar.gz"
    with tarfile.open(old, "w:gz") as archive:
        for name in ("localci.db", "encryption.key"):
            archive.add(root / name, arcname=name)
    target = tmp_path / "isolated"
    assert cli(root, "--restore-trusted-legacy", old, "--destination", target).returncode == 0
    controller = Controller(target)
    assert token_store_from_controller(controller).verify(live)
    assert not token_store_from_controller(controller).verify(revoked)
    rollback = target / "localci.pre-v15.sqlite"
    assert rollback.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(rollback)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (14,)
        assert (
            Fernet(master).decrypt(db.execute("SELECT ciphertext FROM secrets").fetchone()[0])
            == b"fixture-only"
        )
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='credential_key'").fetchone()
    controller.store.close()


def test_revocation_during_upgrade(legacy, monkeypatch):
    from localci import agent_tokens

    root, _, live, _ = legacy
    controller = Controller(root)
    tokens = token_store_from_controller(controller)
    original = agent_tokens.hash_agent_secret

    def race(secret, pepper):
        if pepper == tokens.legacy_pepper:
            assert tokens.revoke(live[4:].split(".")[0])
        return original(secret, pepper)

    monkeypatch.setattr(agent_tokens, "hash_agent_secret", race)
    assert not tokens.verify(live)
    controller.store.close()


@pytest.fixture
def external(tmp_path):
    key = tmp_path / "private"
    key.write_bytes(Fernet.generate_key())
    key.chmod(0o600)
    return key


def test_retention_and_wrong_keys(legacy, tmp_path, external):
    root, master, *_ = legacy
    dest = tmp_path / "separate"
    dest.mkdir()
    other = dest / ".unrelated.tar.gz.partial"
    other.touch()
    os.utime(other, (1, 1))
    with ThreadPoolExecutor(4) as pool:
        paths = sorted(pool.map(lambda _: backup.create_backup(root, external, dest, 2), range(4)))
    assert sorted(dest.iterdir()) == [other, *paths[-2:]]
    before = {p: p.read_bytes() for p in dest.iterdir()}
    key = external.read_bytes()
    for wrong in (master, Fernet.generate_key()):
        external.write_bytes(wrong)
        with pytest.raises((ValueError, InvalidToken)):
            backup.create_backup(root, external, dest, 1)
    external.write_bytes(key)
    (root / "encryption.key").write_bytes(Fernet.generate_key())
    with pytest.raises(ValueError):
        backup.create_backup(root, external, dest, 1)
    assert before == {p: p.read_bytes() for p in dest.iterdir()}
    (root / "encryption.key").write_bytes(master)
    paths[-1].write_bytes(b"corrupt")
    with pytest.raises(InvalidToken):
        backup.create_backup(root, external, dest, 1)
    assert paths[-2].read_bytes() == before[paths[-2]]


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), OSError(28, "No space left")])
def test_failure_preserves_previous(legacy, external, monkeypatch, failure):
    root, *_ = legacy
    path = backup.create_backup(root, external)
    before = path.read_bytes()

    def fail(*args):
        raise failure

    monkeypatch.setattr(backup.os, "link", fail)
    with pytest.raises(type(failure)):
        backup.create_backup(root, external, keep=1)
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == before


def test_permissions_and_missing_key(legacy, external):
    root, *_ = legacy
    external.chmod(0o644)
    with pytest.raises(ValueError):
        backup.create_backup(root, external)
    (root / "encryption.key").unlink()
    with pytest.raises(RuntimeError, match="Restore"):
        Controller(root)
    assert not (root / "encryption.key").exists()
