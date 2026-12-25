"""Signup allowlist and lock key helpers."""

from __future__ import annotations

import hashlib
import re

# Restrict signup to ASCII dot-atoms and DNS names. Never parse a header
# address list or strip control characters from the submitted mailbox.
_ATOM = re.compile(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def signup_mailbox(email: str) -> str | None:
    if len(email) > 254:
        return None
    local, _, domain = email.partition("@")
    if len(local) > 64 or not all(_ATOM.fullmatch(part) for part in local.split(".")):
        return None
    if "." not in domain or not all(_LABEL.fullmatch(label) for label in domain.split(".")):
        return None
    return email.lower()


def signup_allowed(email: str, allowlist: tuple[str, ...]) -> bool:
    mailbox = signup_mailbox(email)
    if mailbox is None:
        return False
    domain_rule = "@" + mailbox.partition("@")[2]
    return any(rule.strip().lower() in (mailbox, domain_rule) for rule in allowlist if rule.isascii())


def signup_lock_key(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


SIGNUP_GLOBAL_KEY = "signup:global"
