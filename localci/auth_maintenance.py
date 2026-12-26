"""Opportunistic pruning for dashboard auth tables."""

from __future__ import annotations

import logging
import os
import time

from localci.auth_signup import SIGNUP_GLOBAL_KEY

PRUNE_MIN_INTERVAL_SECONDS = 300
LOGIN_ATTEMPTS_ROW_CAP = 10_000
PENDING_SIGNUP_ROW_CAP = 5_000
OAUTH_STATE_ROW_CAP = 2_000

_last_prune_at = 0.0
_logger = logging.getLogger(__name__)


def maybe_prune_auth(store, *, force: bool = False) -> None:
    global _last_prune_at
    now = time.time()
    if not force and now - _last_prune_at < PRUNE_MIN_INTERVAL_SECONDS:
        return
    _last_prune_at = now
    prune_auth_tables(store)


def _login_max_failures() -> int:
    return int(os.environ.get("MYCI_LOGIN_MAX_FAILURES", "5"))


def _login_attempt_row_protected(key: str, failures: int, locked_until: float | None, *, now: float) -> bool:
    if key == SIGNUP_GLOBAL_KEY:
        return True
    if locked_until and locked_until > now:
        return True
    if failures >= _login_max_failures():
        return True
    return False


def _evict_login_attempts_over_cap(store, *, cap: int) -> None:
    now = time.time()

    def count() -> int:
        return len(store.rows("SELECT rowid FROM auth_login_attempts"))

    if count() <= cap:
        return
    rows = store.rows("SELECT rowid, key, failures, locked_until FROM auth_login_attempts ORDER BY rowid ASC")
    for row in rows:
        if count() <= cap:
            return
        if _login_attempt_row_protected(
            row["key"],
            row["failures"],
            row["locked_until"],
            now=now,
        ):
            continue
        store.execute("DELETE FROM auth_login_attempts WHERE rowid=?", (row["rowid"],))
    if count() > cap:
        _logger.warning(
            "auth_login_attempts row cap exceeded with protected rows retained (count=%s cap=%s)",
            count(),
            cap,
        )


def prune_auth_tables(store) -> None:
    now = time.time()
    store.execute("DELETE FROM auth_oauth_states WHERE created < ?", (now - 3600,))
    store.execute(
        "DELETE FROM auth_login_attempts WHERE locked_until IS NOT NULL AND locked_until < ?",
        (now,),
    )
    # An address flood must not reset a live lock or detach an SMTP reservation.
    store.execute(
        """DELETE FROM auth_signup_attempts WHERE COALESCE(reserved_until,0)<=? AND
        (resets_at<=? OR (attempts<? AND rowid IN (SELECT rowid FROM auth_signup_attempts
        ORDER BY rowid DESC LIMIT -1 OFFSET ?)))""",
        (now, now, _login_max_failures(), LOGIN_ATTEMPTS_ROW_CAP),
    )
    store.execute("DELETE FROM auth_pending_signups WHERE used = 1 OR expires_at < ?", (now,))
    _evict_login_attempts_over_cap(store, cap=LOGIN_ATTEMPTS_ROW_CAP)
    store.execute(
        "DELETE FROM auth_pending_signups WHERE rowid NOT IN ("
        "SELECT rowid FROM auth_pending_signups ORDER BY rowid DESC LIMIT ?)",
        (PENDING_SIGNUP_ROW_CAP,),
    )
    store.execute(
        "DELETE FROM auth_oauth_states WHERE rowid NOT IN ("
        "SELECT rowid FROM auth_oauth_states ORDER BY rowid DESC LIMIT ?)",
        (OAUTH_STATE_ROW_CAP,),
    )
