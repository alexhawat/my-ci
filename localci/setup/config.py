"""Setup configuration persistence and .env generation."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

from localci.setup.env_file import write_private_env_file

SETUP_VERSION = 1
WEBHOOK_PATH = "/api/github/webhook"
VALID_TARGETS = frozenset({"local", "tailscale", "fly"})
VALID_TAILSCALE_EXPOSURES = frozenset({"serve", "funnel"})
# Tailscale Funnel allows only these HTTPS ports (Serve may use others, e.g. 9443).
TAILSCALE_FUNNEL_HTTPS_PORTS = frozenset({443, 8443, 10000})
DEFAULT_TAILSCALE_SERVE_PORT = 9443
DEFAULT_TAILSCALE_FUNNEL_PORT = 443


@dataclass
class SetupConfig:
    version: int = SETUP_VERSION
    target: str = "local"
    public_url: str = ""
    tailscale_login: str = ""
    host_label: str = "local worker"
    watch_repos: list[str] = field(default_factory=list)
    docker_socket: str = "/var/run/docker.sock"
    data_volume: str = "localci-data"
    webhook_secret_file: str = "runtime/webhook-secret"
    tailscale_exposure: str = "serve"
    tailscale_serve_port: int = DEFAULT_TAILSCALE_SERVE_PORT
    tailscale_funnel_port: int = DEFAULT_TAILSCALE_FUNNEL_PORT
    webhooks: dict[str, dict[str, int]] = field(default_factory=dict)
    build_review_image: bool = True
    configure_webhooks: bool = False

    def webhook_url(self) -> str:
        base = self.public_url.rstrip("/")
        return f"{base}{WEBHOOK_PATH}" if base else ""

    def tailscale_https_port(self) -> int:
        if self.tailscale_exposure == "funnel":
            return self.tailscale_funnel_port
        return self.tailscale_serve_port

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: dict) -> SetupConfig:
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


def validate_setup_config(config: SetupConfig) -> None:
    if config.target not in VALID_TARGETS:
        raise SystemExit(
            f"Invalid deploy target {config.target!r}; choose one of {', '.join(sorted(VALID_TARGETS))}."
        )
    if config.target == "tailscale" and config.tailscale_exposure not in VALID_TAILSCALE_EXPOSURES:
        raise SystemExit(
            f"Invalid Tailscale exposure {config.tailscale_exposure!r}; choose 'serve' or 'funnel'."
        )
    if config.target == "tailscale" and config.tailscale_exposure == "funnel":
        if config.tailscale_funnel_port not in TAILSCALE_FUNNEL_HTTPS_PORTS:
            allowed = ", ".join(str(p) for p in sorted(TAILSCALE_FUNNEL_HTTPS_PORTS))
            raise SystemExit(f"Tailscale Funnel requires --https on one of: {allowed}.")


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, raw = stripped.partition("=")
        values[key.strip()] = raw.strip()
    return values


def _seed_env_from_example(checkout_root: Path) -> dict[str, str]:
    example = checkout_root / ".env.example"
    if not example.is_file():
        return {}
    return parse_env_file(example)


def setup_config_path(checkout_root: Path) -> Path:
    return checkout_root / "runtime" / "myci-setup.json"


def load_setup_config(checkout_root: Path) -> SetupConfig | None:
    path = setup_config_path(checkout_root)
    if not path.is_file():
        return None
    return SetupConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_setup_config(checkout_root: Path, config: SetupConfig, *, dry_run: bool = False) -> Path:
    path = setup_config_path(checkout_root)
    if dry_run:
        return path
    runtime = checkout_root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    old_umask = os.umask(0o077)
    try:
        path.write_text(config.to_json(), encoding="utf-8")
        path.chmod(0o600)
    finally:
        os.umask(old_umask)
    return path


def ensure_webhook_secret(checkout_root: Path, config: SetupConfig, *, dry_run: bool = False) -> Path | None:
    secret_path = checkout_root / config.webhook_secret_file
    if dry_run:
        return secret_path
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if not secret_path.is_file() or not secret_path.read_text(encoding="utf-8").strip():
        old_umask = os.umask(0o077)
        try:
            secret_path.write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
            secret_path.chmod(0o600)
        finally:
            os.umask(old_umask)
    return secret_path


def write_env_file(checkout_root: Path, config: SetupConfig, *, dry_run: bool = False) -> Path | None:
    """Update setup-managed keys in ``.env`` without dropping existing values."""
    if dry_run:
        return None
    env_path = checkout_root / ".env"
    values = parse_env_file(env_path)
    if not values:
        values = _seed_env_from_example(checkout_root)
    values["LOCALCI_URL"] = config.public_url or values.get("LOCALCI_URL", "http://localhost:8787")
    values["LOCALCI_HOST_LABEL"] = config.host_label or values.get("LOCALCI_HOST_LABEL", "local worker")
    values["LOCALCI_TAILSCALE_LOGIN"] = config.tailscale_login or values.get(
        "LOCALCI_TAILSCALE_LOGIN", "setup@example.com"
    )
    webhook = checkout_root / config.webhook_secret_file
    if webhook.is_file() and webhook.read_text(encoding="utf-8").strip():
        values["LOCALCI_WEBHOOK_SECRET_FILE"] = config.webhook_secret_file
    order: list[str] = []
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key = line.split("=", 1)[0].strip()
                if key not in order:
                    order.append(key)
    for key in values:
        if key not in order:
            order.append(key)
    lines = [f"{key}={values[key]}" for key in order]
    write_private_env_file(env_path, "\n".join(lines) + "\n")
    return env_path


def config_from_env() -> dict[str, str]:
    keys = (
        "MYCI_SETUP_TARGET",
        "MYCI_SETUP_URL",
        "MYCI_TAILSCALE_LOGIN",
        "MYCI_WATCH_REPOS",
        "MYCI_HOST_LABEL",
        "MYCI_CONFIGURE_WEBHOOKS",
        "MYCI_BUILD_REVIEW",
        "MYCI_TAILSCALE_EXPOSURE",
        "MYCI_ADMIN_EMAIL",
        "MYCI_ADMIN_PASSWORD",
        "MYCI_GITHUB_CLIENT_ID",
        "MYCI_GITHUB_CLIENT_SECRET",
        "MYCI_GITHUB_ALLOWLIST",
    )
    return {k: os.environ.get(k, "").strip() for k in keys if os.environ.get(k, "").strip()}


def parse_watch_repos(value: str) -> list[str]:
    repos = []
    for part in value.replace(" ", "").split(","):
        if "/" in part:
            repos.append(part)
    return repos
