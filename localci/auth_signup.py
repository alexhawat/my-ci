"""Signup allowlist and lock key helpers."""

from __future__ import annotations


def signup_allowed(email: str, allowlist: tuple[str, ...]) -> bool:
    normalized = email.strip().casefold()
    if not normalized or "@" not in normalized:
        return False
    for entry in allowlist:
        rule = entry.strip().casefold()
        if not rule:
            continue
        if rule.startswith("@") and normalized.endswith(rule):
            return True
        if rule == normalized:
            return True
    return False


def signup_lock_key(email: str) -> str:
    return f"signup:{email.strip().casefold()}"


SIGNUP_GLOBAL_KEY = "signup:global"
