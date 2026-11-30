"""Idempotent GitHub webhook create/update for optional push-triggered polls."""

from __future__ import annotations

import json

from localci.setup.config import WEBHOOK_PATH, SetupConfig
from localci.setup.runner import CommandPlan

EVENTS = ["pull_request", "ping"]


def _repo_hooks(plan: CommandPlan, repo: str) -> list[dict]:
    raw = plan.run(["gh", "api", f"repos/{repo}/hooks"], check=True).stdout
    return json.loads(raw or "[]")


def upsert_repo_webhook(
    plan: CommandPlan,
    repo: str,
    *,
    url: str,
    secret: str,
    existing_id: int | None = None,
) -> int:
    payload = {
        "name": "web",
        "active": True,
        "events": EVENTS,
        "config": {
            "url": url,
            "content_type": "json",
            "secret": secret,
            "insecure_ssl": "0",
        },
    }
    body = json.dumps(payload)
    if existing_id is not None:
        plan.run(
            ["gh", "api", "-X", "PATCH", f"repos/{repo}/hooks/{existing_id}", "--input", "-"],
            input_text=body,
        )
        return existing_id

    for hook in _repo_hooks(plan, repo):
        config = hook.get("config") or {}
        if config.get("url", "").endswith(WEBHOOK_PATH):
            hook_id = int(hook["id"])
            plan.run(
                ["gh", "api", "-X", "PATCH", f"repos/{repo}/hooks/{hook_id}", "--input", "-"],
                input_text=body,
            )
            return hook_id

    result = plan.run(
        ["gh", "api", "-X", "POST", f"repos/{repo}/hooks", "--input", "-"],
        input_text=body,
    )
    created = json.loads(result.stdout or "{}")
    return int(created["id"])


def configure_webhooks(
    plan: CommandPlan,
    config: SetupConfig,
    checkout_root,
    *,
    dry_run_secret: str = "dry-run-webhook-secret",
) -> dict[str, int]:
    """Create or update webhooks for each watch repo. Returns hook ids by repo."""
    from pathlib import Path

    root = Path(checkout_root)
    secret_path = root / config.webhook_secret_file
    secret = dry_run_secret if plan.dry_run else secret_path.read_text(encoding="utf-8").strip()
    url = config.webhook_url()
    if not url:
        raise RuntimeError("Public URL is required to configure GitHub webhooks")

    hook_ids: dict[str, int] = {}
    for repo in config.watch_repos:
        prior = (config.webhooks.get(repo) or {}).get("id")
        hook_ids[repo] = upsert_repo_webhook(plan, repo, url=url, secret=secret, existing_id=prior)
        config.webhooks[repo] = {"id": hook_ids[repo]}
    return hook_ids
