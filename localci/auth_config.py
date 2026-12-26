"""Environment-backed optional dashboard login (MYCI_*)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse


def valid_github_allowlist(entries: tuple[str, ...]) -> bool:
    return bool(entries) and all(
        re.fullmatch(r"org:[A-Za-z0-9][A-Za-z0-9-]*", entry)
        or (re.fullmatch(r"id:[1-9][0-9]{0,18}", entry) and int(entry[3:]) < 2**63)
        for entry in entries
    )


def validate_oauth_base(base_url: str) -> None:
    parsed = urlparse(base_url)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.port == 0
        or not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[a-fA-F0-9:]+\])(?::[0-9]+)?", parsed.netloc)
        or not re.fullmatch(r"(?:/[a-zA-Z0-9._~-]+)*", parsed.path)
        or any(part in (".", "..") for part in parsed.path.split("/"))
        or any(c in base_url for c in "?#;")
        or any(ord(c) <= 32 for c in base_url)
    ):
        raise RuntimeError("LOCALCI_URL must be an HTTP(S) origin with an optional path prefix")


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
    signup_token_ttl_seconds: int
    public_base_url: str
    smtp_host: str
    smtp_port: int
    smtp_username: str
    smtp_password: str
    smtp_from: str
    smtp_starttls: bool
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
    if client_id:
        if not valid_github_allowlist(allowlist):
            raise RuntimeError(
                "MYCI_GITHUB_ALLOWLIST requires id:NUMBER or org:NAME. Replace logins with independently verified IDs and relink legacy users before sign-in."
            )
        validate_oauth_base(base_url)
    local_auth = _truthy("MYCI_LOCAL_AUTH_ENABLED")
    signup_enabled = _truthy("MYCI_SIGNUP_ENABLED")
    signup_allowlist = _split_csv("MYCI_SIGNUP_ALLOWLIST")
    if signup_enabled and not local_auth:
        raise RuntimeError("MYCI_LOCAL_AUTH_ENABLED is required when MYCI_SIGNUP_ENABLED is set")
    if signup_enabled and not signup_allowlist:
        raise RuntimeError("MYCI_SIGNUP_ALLOWLIST is required when MYCI_SIGNUP_ENABLED is set")
    public_base_url = os.environ.get("MYCI_PUBLIC_BASE_URL", "").strip().rstrip("/")
    smtp_host = os.environ.get("MYCI_SMTP_HOST", "").strip()
    smtp_from = os.environ.get("MYCI_SMTP_FROM", "").strip()
    if signup_enabled:
        if not public_base_url:
            raise RuntimeError("MYCI_PUBLIC_BASE_URL is required when MYCI_SIGNUP_ENABLED is set")
        if not smtp_host or not smtp_from:
            raise RuntimeError(
                "MYCI_SMTP_HOST and MYCI_SMTP_FROM are required when MYCI_SIGNUP_ENABLED is set"
            )
    smtp_port = int(os.environ.get("MYCI_SMTP_PORT", "587"))
    smtp_starttls = (
        _truthy("MYCI_SMTP_STARTTLS")
        if os.environ.get("MYCI_SMTP_STARTTLS", "").strip()
        else smtp_port != 465
    )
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
        signup_token_ttl_seconds=int(os.environ.get("MYCI_SIGNUP_TOKEN_TTL_SECONDS", "1800")),
        public_base_url=public_base_url,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_username=os.environ.get("MYCI_SMTP_USERNAME", "").strip(),
        smtp_password=os.environ.get("MYCI_SMTP_PASSWORD", ""),
        smtp_from=smtp_from,
        smtp_starttls=smtp_starttls,
        admin_email=os.environ.get("MYCI_ADMIN_EMAIL", "").strip().casefold(),
        admin_password=os.environ.get("MYCI_ADMIN_PASSWORD", ""),
        max_login_failures=int(os.environ.get("MYCI_LOGIN_MAX_FAILURES", "5")),
        login_lockout_seconds=int(os.environ.get("MYCI_LOGIN_LOCKOUT_SECONDS", "900")),
    )


def github_oauth_configured(config: AuthConfig) -> bool:
    return bool(config.github_client_id and config.github_client_secret)
