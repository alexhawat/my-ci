"""Opportunistic pruning for dashboard auth tables."""

from __future__ import annotations

import time

PRUNE_MIN_INTERVAL_SECONDS = 300
LOGIN_ATTEMPTS_ROW_CAP = 10_000
PENDING_SIGNUP_ROW_CAP = 5_000
OAUTH_STATE_ROW_CAP = 2_000

_last_prune_at = 0.0


def maybe_prune_auth(store, *, force: bool = False) -> None:
    global _last_prune_at
    now = time.time()
    if not force and now - _last_prune_at < PRUNE_MIN_INTERVAL_SECONDS:
        return
    _last_prune_at = now
    prune_auth_tables(store)


def prune_auth_tables(store) -> None:
    now = time.time()
    store.execute("DELETE FROM auth_oauth_states WHERE created < ?", (now - 3600,))
    store.execute(
        "DELETE FROM auth_login_attempts WHERE locked_until IS NOT NULL AND locked_until < ?",
        (now,),
    )
    store.execute("DELETE FROM auth_pending_signups WHERE used = 1 OR expires_at < ?", (now,))
    store.execute(
        "DELETE FROM auth_login_attempts WHERE rowid NOT IN ("
        "SELECT rowid FROM auth_login_attempts ORDER BY rowid DESC LIMIT ?)",
        (LOGIN_ATTEMPTS_ROW_CAP,),
    )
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
