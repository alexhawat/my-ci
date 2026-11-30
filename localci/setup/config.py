"""Setup configuration persistence and .env generation."""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path

SETUP_VERSION = 1
WEBHOOK_PATH = "/api/github/webhook"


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
    tailscale_serve_port: int = 9443
    webhooks: dict[str, dict[str, int]] = field(default_factory=dict)
    build_review_image: bool = True
    configure_webhooks: bool = False

    def webhook_url(self) -> str:
        base = self.public_url.rstrip("/")
        return f"{base}{WEBHOOK_PATH}" if base else ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: dict) -> SetupConfig:
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


def setup_config_path(checkout_root: Path) -> Path:
    return checkout_root / "runtime" / "myci-setup.json"


def load_setup_config(checkout_root: Path) -> SetupConfig | None:
    path = setup_config_path(checkout_root)
    if not path.is_file():
        return None
    return SetupConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))


def save_setup_config(checkout_root: Path, config: SetupConfig) -> Path:
    runtime = checkout_root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    path = setup_config_path(checkout_root)
    old_umask = os.umask(0o077)
    try:
        path.write_text(config.to_json(), encoding="utf-8")
        path.chmod(0o600)
    finally:
        os.umask(old_umask)
    return path


def ensure_webhook_secret(checkout_root: Path, config: SetupConfig) -> Path:
    secret_path = checkout_root / config.webhook_secret_file
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if not secret_path.is_file() or not secret_path.read_text(encoding="utf-8").strip():
        old_umask = os.umask(0o077)
        try:
            secret_path.write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
            secret_path.chmod(0o600)
        finally:
            os.umask(old_umask)
    return secret_path


def write_env_file(checkout_root: Path, config: SetupConfig) -> Path:
    env_path = checkout_root / ".env"
    example = checkout_root / ".env.example"
    lines: list[str] = []
    if example.is_file():
        for line in example.read_text(encoding="utf-8").splitlines():
            if line.startswith("LOCALCI_URL="):
                lines.append(f"LOCALCI_URL={config.public_url or 'http://localhost:8787'}")
            elif line.startswith("LOCALCI_HOST_LABEL="):
                lines.append(f'LOCALCI_HOST_LABEL="{config.host_label}"')
            elif line.startswith("LOCALCI_TAILSCALE_LOGIN="):
                lines.append(f"LOCALCI_TAILSCALE_LOGIN={config.tailscale_login or 'setup@example.com'}")
            else:
                lines.append(line)
    else:
        lines = [
            f"LOCALCI_URL={config.public_url or 'http://localhost:8787'}",
            f'LOCALCI_HOST_LABEL="{config.host_label}"',
            f"LOCALCI_TAILSCALE_LOGIN={config.tailscale_login or 'setup@example.com'}",
        ]
    webhook = checkout_root / config.webhook_secret_file
    if webhook.is_file():
        lines.append(f"LOCALCI_WEBHOOK_SECRET_FILE={config.webhook_secret_file}")
    text = "\n".join(lines) + "\n"
    env_path.write_text(text, encoding="utf-8")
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
    )
    return {k: os.environ.get(k, "").strip() for k in keys if os.environ.get(k, "").strip()}


def parse_watch_repos(value: str) -> list[str]:
    repos = []
    for part in value.replace(" ", "").split(","):
        if "/" in part:
            repos.append(part)
    return repos
