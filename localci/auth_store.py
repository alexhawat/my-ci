"""SQLite persistence for dashboard login users and sessions."""

from __future__ import annotations

import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from localci.auth_maintenance import maybe_prune_auth
from localci.auth_tokens import hash_signup_token, new_signup_token

_hasher = PasswordHasher()
# Mitigate login timing differences when the email is unknown.
_TIMING_STUB_HASH = _hasher.hash("localci-auth-unknown-email-stub")


@dataclass(frozen=True)
class AuthUser:
    id: str
    email: str
    github_login: str | None
    provider: str


@dataclass(frozen=True)
class AuthSession:
    id: str
    user_id: str
    csrf_token: str
    expires_at: float


class AuthStore:
    def __init__(self, store):
        self.store = store

    def _after_auth_write(self) -> None:
        maybe_prune_auth(self.store)

    def create_local_user(self, email: str, password: str) -> AuthUser:
        normalized = email.strip().casefold()
        if not normalized or "@" not in normalized:
            raise ValueError("A valid email address is required")
        if not password:
            raise ValueError("Password is required")
        user_id = uuid.uuid4().hex
        password_hash = _hasher.hash(password)
        created = time.time()
        try:
            self.store.execute(
                "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) "
                "VALUES(?,?,?,?,?,?)",
                (user_id, normalized, password_hash, None, "local", created),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("That email is already registered") from exc
        self._after_auth_write()
        return AuthUser(user_id, normalized, None, "local")

    def create_local_user_from_hash(self, email: str, password_hash: str) -> AuthUser:
        normalized = email.strip().casefold()
        if not normalized or "@" not in normalized or not password_hash:
            raise ValueError("A valid email address is required")
        user_id = uuid.uuid4().hex
        created = time.time()
        try:
            self.store.execute(
                "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) "
                "VALUES(?,?,?,?,?,?)",
                (user_id, normalized, password_hash, None, "local", created),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("That email is already registered") from exc
        self._after_auth_write()
        return AuthUser(user_id, normalized, None, "local")

    def upsert_github_user(self, login: str, email: str | None) -> AuthUser:
        login_key = login.strip()
        rows = self.store.rows("SELECT * FROM auth_users WHERE github_login=? COLLATE NOCASE", (login_key,))
        if rows:
            row = rows[0]
            return AuthUser(row["id"], row["email"], row["github_login"], row["provider"])
        user_id = uuid.uuid4().hex
        normalized = (email or f"{login_key}@users.noreply.github.com").strip().casefold()
        created = time.time()
        try:
            self.store.execute(
                "INSERT INTO auth_users(id,email,password_hash,github_login,provider,created) VALUES(?,?,?,?,?,?)",
                (user_id, normalized, "", login_key, "github", created),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("That GitHub identity conflicts with an existing account") from exc
        return AuthUser(user_id, normalized, login_key, "github")

    def user_by_email(self, email: str) -> AuthUser | None:
        rows = self.store.rows(
            "SELECT id,email,github_login,provider FROM auth_users WHERE email=?",
            (email.strip().casefold(),),
        )
        if not rows:
            return None
        row = rows[0]
        return AuthUser(row["id"], row["email"], row["github_login"], row["provider"])

    def password_hash_for(self, user_id: str) -> str | None:
        rows = self.store.rows("SELECT password_hash FROM auth_users WHERE id=?", (user_id,))
        if not rows:
            return None
        value = rows[0]["password_hash"]
        return value if value else None

    def verify_local_password(self, email: str, password: str) -> AuthUser | None:
        rows = self.store.rows(
            "SELECT id,email,github_login,provider,password_hash FROM auth_users WHERE email=? AND provider='local'",
            (email.strip().casefold(),),
        )
        if not rows:
            try:
                _hasher.verify(_TIMING_STUB_HASH, password)
            except VerifyMismatchError:
                pass
            return None
        row = rows[0]
        try:
            _hasher.verify(row["password_hash"], password)
        except VerifyMismatchError:
            return None
        if _hasher.check_needs_rehash(row["password_hash"]):
            self.store.execute(
                "UPDATE auth_users SET password_hash=? WHERE id=?",
                (_hasher.hash(password), row["id"]),
            )
        return AuthUser(row["id"], row["email"], row["github_login"], row["provider"])

    def create_session(self, user_id: str, *, ttl: int) -> AuthSession:
        session_id = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = time.time()
        expires = now + ttl
        self.store.execute(
            "INSERT INTO auth_sessions(id,user_id,csrf_token,created,expires_at) VALUES(?,?,?,?,?)",
            (session_id, user_id, csrf, now, expires),
        )
        return AuthSession(session_id, user_id, csrf, expires)

    def get_session(self, session_id: str) -> AuthSession | None:
        rows = self.store.rows(
            "SELECT id,user_id,csrf_token,expires_at FROM auth_sessions WHERE id=?", (session_id,)
        )
        if not rows:
            return None
        row = rows[0]
        if row["expires_at"] < time.time():
            self.delete_session(session_id)
            return None
        return AuthSession(row["id"], row["user_id"], row["csrf_token"], row["expires_at"])

    def delete_session(self, session_id: str) -> None:
        self.store.execute("DELETE FROM auth_sessions WHERE id=?", (session_id,))

    def queue_signup_verification(self, email: str, password: str, *, ttl_seconds: int) -> str:
        normalized = email.strip().casefold()
        password_hash = _hasher.hash(password)
        raw_token = new_signup_token()
        token_hash = hash_signup_token(raw_token)
        now = time.time()
        self.store.execute("DELETE FROM auth_pending_signups WHERE email=?", (normalized,))
        self.store.execute(
            "INSERT INTO auth_pending_signups(email,token_hash,password_hash,created,expires_at,used) "
            "VALUES(?,?,?,?,?,0)",
            (normalized, token_hash, password_hash, now, now + ttl_seconds),
        )
        self._after_auth_write()
        return raw_token

    def consume_pending_signup(self, token_hash: str) -> tuple[str, str] | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT email,password_hash,expires_at,used FROM auth_pending_signups WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if not row or row["used"] or row["expires_at"] < now:
                return None
            db.execute(
                "UPDATE auth_pending_signups SET used=1 WHERE token_hash=?",
                (token_hash,),
            )
        self._after_auth_write()
        return row["email"], row["password_hash"]

    def prune_auth_data(self) -> None:
        from localci.auth_maintenance import prune_auth_tables

        prune_auth_tables(self.store)

    def save_oauth_state(self, state: str) -> None:
        self.store.execute("INSERT INTO auth_oauth_states(state,created) VALUES(?,?)", (state, time.time()))
        self._after_auth_write()

    def consume_oauth_state(self, state: str, *, max_age: int = 600) -> bool:
        rows = self.store.rows("SELECT created FROM auth_oauth_states WHERE state=?", (state,))
        if not rows:
            return False
        self.store.execute("DELETE FROM auth_oauth_states WHERE state=?", (state,))
        return time.time() - rows[0]["created"] <= max_age

    def record_login_failure(self, key: str) -> int:
        rows = self.store.rows("SELECT failures,locked_until FROM auth_login_attempts WHERE key=?", (key,))
        if not rows:
            self.store.execute(
                "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
                (key, 1, None),
            )
            self._after_auth_write()
            return 1
        failures = rows[0]["failures"] + 1
        locked_until = rows[0]["locked_until"]
        self.store.execute(
            "UPDATE auth_login_attempts SET failures=?, locked_until=? WHERE key=?",
            (failures, locked_until, key),
        )
        self._after_auth_write()
        return failures

    def clear_login_failures(self, key: str) -> None:
        self.store.execute("DELETE FROM auth_login_attempts WHERE key=?", (key,))

    def is_locked(self, key: str, *, max_failures: int, lockout_seconds: int) -> bool:
        rows = self.store.rows("SELECT failures,locked_until FROM auth_login_attempts WHERE key=?", (key,))
        if not rows:
            return False
        locked_until = rows[0]["locked_until"]
        now = time.time()
        if locked_until and locked_until > now:
            return True
        if locked_until and locked_until <= now:
            self.store.execute(
                "UPDATE auth_login_attempts SET failures=0, locked_until=NULL WHERE key=?", (key,)
            )
            return False
        if rows[0]["failures"] >= max_failures:
            until = now + lockout_seconds
            self.store.execute("UPDATE auth_login_attempts SET locked_until=? WHERE key=?", (until, key))
            return True
        return False

    def signup_global_capped(self, key: str, *, max_per_window: int, window_seconds: int) -> bool:
        rows = self.store.rows("SELECT failures,locked_until FROM auth_login_attempts WHERE key=?", (key,))
        if not rows:
            return False
        now = time.time()
        locked_until = rows[0]["locked_until"]
        if locked_until and locked_until <= now:
            self.store.execute("DELETE FROM auth_login_attempts WHERE key=?", (key,))
            return False
        return rows[0]["failures"] >= max_per_window

    def record_signup_global(self, key: str, *, window_seconds: int) -> None:
        rows = self.store.rows("SELECT failures,locked_until FROM auth_login_attempts WHERE key=?", (key,))
        now = time.time()
        if not rows:
            self.store.execute(
                "INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)",
                (key, 1, now + window_seconds),
            )
            return
        locked_until = rows[0]["locked_until"]
        if locked_until and locked_until <= now:
            self.store.execute(
                "UPDATE auth_login_attempts SET failures=1, locked_until=? WHERE key=?",
                (now + window_seconds, key),
            )
            return
        failures = rows[0]["failures"] + 1
        until = locked_until if locked_until else now + window_seconds
        self.store.execute(
            "UPDATE auth_login_attempts SET failures=?, locked_until=? WHERE key=?",
            (failures, until, key),
        )
        self._after_auth_write()
