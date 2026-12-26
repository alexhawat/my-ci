"""SQLite persistence for dashboard login users and sessions."""

from __future__ import annotations

import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from localci.auth_config import AuthConfig
from localci.auth_maintenance import maybe_prune_auth
from localci.auth_signup import SIGNUP_GLOBAL_KEY, signup_lock_key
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

    def relink_github_user(self, user_id: str, github_id: int) -> None:
        """Offline only. The operator must independently verify both IDs."""
        if type(github_id) is not int or not 0 < github_id < 2**63:
            raise ValueError("Invalid GitHub ID")
        try:
            with self.store.connect() as db:
                changed = db.execute(
                    "UPDATE auth_users SET provider_id=? WHERE id=? AND provider='github' AND provider_id IS NULL",
                    (github_id, user_id),
                )
                if changed.rowcount != 1:
                    raise ValueError("Expected an unlinked GitHub user")
        except sqlite3.IntegrityError as exc:
            raise ValueError("GitHub ID already linked") from exc

    def upsert_github_user(self, github_id: int, login: str, email: str | None) -> AuthUser:
        if type(github_id) is not int or not 0 < github_id < 2**63:
            raise ValueError("Invalid GitHub ID")
        login_key = login.strip()
        normalized = (email or f"{github_id}@users.noreply.github.com").strip().casefold()
        try:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT id,email FROM auth_users WHERE provider='github' AND provider_id=?", (github_id,)
                ).fetchone()
                if row:
                    db.execute("UPDATE auth_users SET github_login=? WHERE id=?", (login_key, row["id"]))
                    return AuthUser(row["id"], row["email"], login_key, "github")
                if db.execute(
                    "SELECT 1 FROM auth_users WHERE provider='github' AND provider_id IS NULL AND github_login=? COLLATE NOCASE",
                    (login_key,),
                ).fetchone():
                    raise ValueError("Legacy GitHub login requires operator verification")
                user_id = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO auth_users(id,email,github_login,provider,created,provider_id) VALUES(?,?,?,?,?,?)",
                    (user_id, normalized, login_key, "github", time.time(), github_id),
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

    def reserve_signup(self, email: str, config: AuthConfig, *, eligible: bool) -> str | None:
        """Count a valid mailbox attempt and claim capacity before leaving the transaction."""
        maybe_prune_auth(self.store)
        key = signup_lock_key(email)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute(
                "SELECT attempts,resets_at,reserved_until FROM auth_signup_attempts WHERE address_hash=?",
                (key,),
            ).fetchone()
            if row and row["resets_at"] > now:
                if row["attempts"] >= config.max_login_failures:
                    return None
                attempts, resets_at = row["attempts"] + 1, row["resets_at"]
            else:
                attempts, resets_at = 1, now + config.login_lockout_seconds
            db.execute(
                """INSERT INTO auth_signup_attempts(address_hash,attempts,resets_at) VALUES(?,?,?)
                ON CONFLICT(address_hash) DO UPDATE SET attempts=excluded.attempts,resets_at=excluded.resets_at""",
                (key, attempts, resets_at),
            )
            if not eligible or (row and (row["reserved_until"] or 0) > now):
                return None
            if db.execute("SELECT 1 FROM auth_users WHERE email=?", (email,)).fetchone():
                return None
            used = db.execute(
                "SELECT failures FROM auth_login_attempts WHERE key=? AND locked_until>?",
                (SIGNUP_GLOBAL_KEY, now),
            ).fetchone()
            active = db.execute(
                "SELECT count(*) FROM auth_signup_attempts WHERE reserved_until>?", (now,)
            ).fetchone()[0]
            if active + (used[0] if used else 0) >= config.signup_max_per_window:
                return None
            raw_token = new_signup_token()
            # A crashed sender holds a slot for at most one quota window.
            db.execute(
                "UPDATE auth_signup_attempts SET reservation=?,reserved_until=? WHERE address_hash=?",
                (hash_signup_token(raw_token), now + config.signup_window_seconds, key),
            )
            return raw_token

    def finish_signup_delivery(self, email: str, raw_token: str, config: AuthConfig, *, sent: bool) -> None:
        """Only the current reservation can publish a token and charge for it, once."""
        token_hash = hash_signup_token(raw_token)
        with self.store.connect() as db:
            now = time.time()
            released = db.execute(
                """UPDATE auth_signup_attempts SET reservation=NULL,reserved_until=NULL
                WHERE address_hash=? AND reservation=? AND reserved_until>?""",
                (signup_lock_key(email), token_hash, now),
            )
            if not sent or not released.rowcount:
                return
            db.execute(
                """INSERT OR REPLACE INTO auth_pending_signups(email,token_hash,created,expires_at,used)
                VALUES(?,?,?,?,0)""",
                (email, token_hash, now, now + config.signup_token_ttl_seconds),
            )
            db.execute(
                """INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,1,?)
                ON CONFLICT(key) DO UPDATE SET
                    failures=CASE WHEN locked_until>? THEN failures+1 ELSE 1 END,
                    locked_until=CASE WHEN locked_until>? THEN locked_until ELSE excluded.locked_until END""",
                (SIGNUP_GLOBAL_KEY, now + config.signup_window_seconds, now, now),
            )

    def peek_pending_signup(self, token_hash: str) -> str | None:
        rows = self.store.rows(
            "SELECT email,expires_at,used FROM auth_pending_signups WHERE token_hash=?",
            (token_hash,),
        )
        if not rows:
            return None
        row = rows[0]
        if row["used"] or row["expires_at"] < time.time():
            return None
        return row["email"]

    def consume_pending_signup(self, token_hash: str) -> str | None:
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT email,expires_at,used FROM auth_pending_signups WHERE token_hash=?",
                (token_hash,),
            ).fetchone()
            if not row or row["used"] or row["expires_at"] < now:
                return None
            db.execute(
                "UPDATE auth_pending_signups SET used=1 WHERE token_hash=?",
                (token_hash,),
            )
        self._after_auth_write()
        return row["email"]

    def prune_auth_data(self) -> None:
        from localci.auth_maintenance import prune_auth_tables

        prune_auth_tables(self.store)

    def save_oauth_state(self, state: str, challenge: str, next_path: str) -> None:
        self.store.execute(
            "INSERT INTO auth_oauth_states(state,created,challenge,next_path) VALUES(?,?,?,?)",
            (state, time.time(), challenge, next_path),
        )
        self._after_auth_write()

    def consume_oauth_state(self, state: str, challenge: str, max_age: int) -> str | None:
        with self.store.connect() as db:
            row = db.execute(
                "DELETE FROM auth_oauth_states WHERE state=? AND challenge=? RETURNING created,next_path",
                (state, challenge),
            ).fetchone()
            if row and 0 <= time.time() - row["created"] < max_age:
                return row["next_path"]
            return None

    def reserve_login(self, key: str, config: AuthConfig) -> float | None:
        """Charge in-flight checks as failures so concurrent requests cannot bypass the cap."""
        maybe_prune_auth(self.store)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute(
                "SELECT failures,locked_until FROM auth_login_attempts WHERE key=?", (key,)
            ).fetchone()
            # For source keys locked_until is the window expiry, even below threshold.
            attempts, expiry = 0, now + config.login_lockout_seconds
            if row and row["locked_until"] > now:
                attempts, expiry = row["failures"], row["locked_until"]
            if attempts >= config.max_login_failures:
                return None
            db.execute(
                """INSERT INTO auth_login_attempts(key,failures,locked_until) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET failures=excluded.failures, locked_until=excluded.locked_until""",
                (key, attempts + 1, expiry),
            )
            return expiry

    def refund_login(self, key: str, expiry: float) -> None:
        """A valid password refunds only its own slot in the original window."""
        self.store.execute(
            "UPDATE auth_login_attempts SET failures=failures-1 WHERE key=? AND locked_until=? AND failures>0",
            (key, expiry),
        )
