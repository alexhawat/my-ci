"""One-time token hashing for signup verification."""

from __future__ import annotations

import hashlib
import secrets


def new_signup_token() -> str:
    return secrets.token_urlsafe(32)


def hash_signup_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
