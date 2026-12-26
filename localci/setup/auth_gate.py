"""Optional dashboard login gates for Tailscale serve vs funnel."""

from __future__ import annotations

import secrets
import sys
from importlib.util import find_spec
from pathlib import Path

from localci.auth_config import valid_github_allowlist
from localci.setup.env_file import write_private_env_file

TRUTHY = frozenset({"1", "true", "yes", "on"})

FUNNEL_PUBLIC_WARNING = (
    "Tailscale Funnel exposes the dashboard on the public internet. "
    "Optional dashboard login (MYCI_AUTH_ENABLED) is not available in this checkout, "
    "so anyone who discovers the URL can use the dashboard unless Tailscale ACLs block them."
)


def dashboard_auth_supported() -> bool:
    """True when optional-login code from the auth PR is present."""
    return find_spec("localci.auth_service") is not None


def _env_values(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, raw = stripped.partition("=")
        values[key.strip()] = raw.strip().strip('"')
    return values


def dashboard_auth_ready(checkout_root: Path) -> bool:
    """Session secret plus at least one sign-in provider are configured."""
    env = _env_values(checkout_root / ".env")
    if env.get("MYCI_AUTH_ENABLED", "").strip().lower() not in TRUTHY:
        return False
    if not env.get("MYCI_SESSION_SECRET", "").strip():
        return False
    github_id = env.get("MYCI_GITHUB_CLIENT_ID", "").strip()
    github_secret = env.get("MYCI_GITHUB_CLIENT_SECRET", "").strip()
    entries = tuple(part.strip() for part in env.get("MYCI_GITHUB_ALLOWLIST", "").split(","))
    github_oauth = bool(github_id and github_secret and valid_github_allowlist(entries))
    local_on = env.get("MYCI_LOCAL_AUTH_ENABLED", "").strip().lower() in TRUTHY
    local_admin = env.get("MYCI_ADMIN_EMAIL", "").strip() and env.get("MYCI_ADMIN_PASSWORD", "").strip()
    return bool(github_oauth or (local_on and local_admin))


def append_env_lines(checkout_root: Path, lines: dict[str, str], *, dry_run: bool = False) -> None:
    if dry_run:
        return
    path = checkout_root / ".env"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    updates = {**_env_values(path), **lines}
    ordered_keys = []
    for line in existing.splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in updates and key not in ordered_keys:
                ordered_keys.append(key)
    for key in updates:
        if key not in ordered_keys:
            ordered_keys.append(key)
    rendered = "\n".join(f"{k}={updates[k]}" for k in ordered_keys) + "\n"
    write_private_env_file(path, rendered)


def offer_dashboard_login(
    checkout_root: Path,
    *,
    yes: bool,
    require: bool,
    env_overrides: dict[str, str] | None = None,
    dry_run: bool = False,
) -> bool:
    """Enable MYCI_AUTH_ENABLED and write a session secret when supported. Returns configured."""
    if not dashboard_auth_supported():
        return False
    if dashboard_auth_ready(checkout_root):
        return True

    prompt = (
        "Enable dashboard login (MYCI_AUTH_ENABLED) before exposing the dashboard?"
        if not require
        else "Dashboard login is required before Tailscale Funnel. Configure it now?"
    )
    if not require and yes:
        return False
    from localci.setup.prompts import confirm

    if not confirm(prompt, default_yes=require, yes=yes):
        if require:
            raise SystemExit("Tailscale Funnel requires dashboard login to be configured.")
        return False

    from localci.setup.config import config_from_env
    from localci.setup.prompts import prompt

    env_overrides = env_overrides or config_from_env()
    secret = env_overrides.get("MYCI_SESSION_SECRET") or secrets.token_hex(32)
    updates: dict[str, str] = {
        "MYCI_AUTH_ENABLED": "true",
        "MYCI_SESSION_SECRET": secret,
    }
    github_id = env_overrides.get("MYCI_GITHUB_CLIENT_ID", "")
    github_secret = env_overrides.get("MYCI_GITHUB_CLIENT_SECRET", "")
    admin_email = env_overrides.get("MYCI_ADMIN_EMAIL", "")
    admin_password = env_overrides.get("MYCI_ADMIN_PASSWORD", "")
    allowlist = env_overrides.get("MYCI_GITHUB_ALLOWLIST", "").strip()
    if github_id and github_secret:
        updates["MYCI_GITHUB_CLIENT_ID"] = github_id
        updates["MYCI_GITHUB_CLIENT_SECRET"] = github_secret
        if allowlist:
            updates["MYCI_GITHUB_ALLOWLIST"] = allowlist
    elif admin_email and admin_password:
        updates["MYCI_LOCAL_AUTH_ENABLED"] = "true"
        updates["MYCI_ADMIN_EMAIL"] = admin_email
        updates["MYCI_ADMIN_PASSWORD"] = admin_password
    elif yes:
        if require:
            raise SystemExit(
                "Dashboard login for Funnel requires MYCI_GITHUB_CLIENT_ID/SECRET/ALLOWLIST or "
                "MYCI_ADMIN_EMAIL/MYCI_ADMIN_PASSWORD in the environment with --yes."
            )
        return False
    else:
        choice = prompt("Provider: 'github' or 'local'", "local", yes=False).casefold()
        if choice == "github":
            updates["MYCI_GITHUB_CLIENT_ID"] = prompt("GitHub OAuth client ID", github_id, yes=False)
            updates["MYCI_GITHUB_CLIENT_SECRET"] = prompt("GitHub OAuth client secret", "", yes=False)
            updates["MYCI_GITHUB_ALLOWLIST"] = prompt(
                "GitHub allowlist (comma-separated id:NUMBER or org:NAME)",
                allowlist,
                yes=False,
            )
        else:
            updates["MYCI_LOCAL_AUTH_ENABLED"] = "true"
            updates["MYCI_ADMIN_EMAIL"] = prompt("Admin email", admin_email, yes=False)
            updates["MYCI_ADMIN_PASSWORD"] = prompt("Admin password", "", yes=False)
    if "MYCI_GITHUB_CLIENT_ID" in updates and not valid_github_allowlist(
        tuple(part.strip() for part in updates.get("MYCI_GITHUB_ALLOWLIST", "").split(","))
    ):
        raise SystemExit("Set MYCI_GITHUB_ALLOWLIST to verified id:NUMBER or org:NAME entries.")
    append_env_lines(checkout_root, updates, dry_run=dry_run)
    if dry_run:
        return False
    ready = dashboard_auth_ready(checkout_root)
    if require and not ready:
        raise SystemExit("Dashboard login is still incomplete after setup.")
    return ready


def gate_tailscale_exposure(
    checkout_root: Path,
    config,
    *,
    yes: bool,
    accept_public_funnel: bool,
    env_overrides: dict[str, str] | None = None,
    dry_run: bool = False,
) -> None:
    if config.target != "tailscale":
        return
    if config.tailscale_exposure == "serve":
        if dashboard_auth_supported():
            offer_dashboard_login(
                checkout_root, yes=yes, require=False, env_overrides=env_overrides, dry_run=dry_run
            )
        return

    if dashboard_auth_supported():
        if not dashboard_auth_ready(checkout_root):
            offer_dashboard_login(
                checkout_root, yes=yes, require=True, env_overrides=env_overrides, dry_run=dry_run
            )
        if dry_run:
            return
        if not dashboard_auth_ready(checkout_root):
            raise SystemExit(
                "Tailscale Funnel requires MYCI_AUTH_ENABLED, MYCI_SESSION_SECRET, "
                "and at least one provider (GitHub OAuth or local admin credentials)."
            )
        return

    print(FUNNEL_PUBLIC_WARNING, file=sys.stderr)
    if yes:
        if not accept_public_funnel:
            raise SystemExit("Tailscale Funnel without login requires --accept-public-funnel with --yes.")
        return
    from localci.setup.prompts import confirm

    if not confirm("Continue with a public dashboard and no login?", default_yes=False, yes=False):
        raise SystemExit("Tailscale Funnel cancelled.")
