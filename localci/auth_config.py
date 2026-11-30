"""Environment-backed optional dashboard login (MYCI_*)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _split_csv(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True)
class AuthConfig:
    enabled: bool
    session_secret: bytes
    secure_cookies: bool
    session_max_age: int
    github_client_id: str
    github_client_secret: str
    github_allowlist: tuple[str, ...]
    local_auth: bool
    signup_enabled: bool
    signup_allowlist: tuple[str, ...]
    signup_max_per_window: int
    signup_window_seconds: int
    admin_email: str
    admin_password: str
    max_login_failures: int
    login_lockout_seconds: int


def load_auth_config(base_url: str) -> AuthConfig | None:
    if not _truthy("MYCI_AUTH_ENABLED"):
        return None
    secret = os.environ.get("MYCI_SESSION_SECRET", "").strip()
    if not secret:
        raise RuntimeError("MYCI_AUTH_ENABLED is set but MYCI_SESSION_SECRET is missing")
    parsed = urlparse(base_url)
    secure_default = parsed.scheme == "https"
    secure = (
        _truthy("MYCI_SECURE_COOKIES")
        if os.environ.get("MYCI_SECURE_COOKIES", "").strip()
        else secure_default
    )
    max_age = int(os.environ.get("MYCI_SESSION_MAX_AGE", "604800"))
    client_id = os.environ.get("MYCI_GITHUB_CLIENT_ID", "").strip()
    client_secret = os.environ.get("MYCI_GITHUB_CLIENT_SECRET", "").strip()
    if bool(client_id) ^ bool(client_secret):
        raise RuntimeError("Set both MYCI_GITHUB_CLIENT_ID and MYCI_GITHUB_CLIENT_SECRET or neither")
    allowlist = _split_csv("MYCI_GITHUB_ALLOWLIST")
    if client_id and client_secret and not allowlist:
        raise RuntimeError("MYCI_GITHUB_ALLOWLIST is required when GitHub OAuth credentials are set")
    local_auth = _truthy("MYCI_LOCAL_AUTH_ENABLED")
    signup_enabled = _truthy("MYCI_SIGNUP_ENABLED")
    signup_allowlist = _split_csv("MYCI_SIGNUP_ALLOWLIST")
    if signup_enabled and not local_auth:
        raise RuntimeError("MYCI_LOCAL_AUTH_ENABLED is required when MYCI_SIGNUP_ENABLED is set")
    if signup_enabled and not signup_allowlist:
        raise RuntimeError("MYCI_SIGNUP_ALLOWLIST is required when MYCI_SIGNUP_ENABLED is set")
    return AuthConfig(
        enabled=True,
        session_secret=secret.encode(),
        secure_cookies=secure,
        session_max_age=max_age,
        github_client_id=client_id,
        github_client_secret=client_secret,
        github_allowlist=allowlist,
        local_auth=local_auth,
        signup_enabled=signup_enabled,
        signup_allowlist=signup_allowlist,
        signup_max_per_window=int(os.environ.get("MYCI_SIGNUP_MAX_PER_WINDOW", "5")),
        signup_window_seconds=int(os.environ.get("MYCI_SIGNUP_WINDOW_SECONDS", "3600")),
        admin_email=os.environ.get("MYCI_ADMIN_EMAIL", "").strip().casefold(),
        admin_password=os.environ.get("MYCI_ADMIN_PASSWORD", ""),
        max_login_failures=int(os.environ.get("MYCI_LOGIN_MAX_FAILURES", "5")),
        login_lockout_seconds=int(os.environ.get("MYCI_LOGIN_LOCKOUT_SECONDS", "900")),
    )


def github_oauth_configured(config: AuthConfig) -> bool:
    return bool(config.github_client_id and config.github_client_secret)
