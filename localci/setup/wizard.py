"""Interactive and non-interactive first-run setup."""

from __future__ import annotations

import sys
from pathlib import Path

from localci.setup import gh_auth, preflight, webhooks
from localci.setup.auth_gate import gate_tailscale_exposure
from localci.setup.config import (
    SetupConfig,
    config_from_env,
    ensure_webhook_secret,
    load_setup_config,
    parse_watch_repos,
    save_setup_config,
    write_env_file,
)
from localci.setup.fly_experimental import gate_fly_deploy
from localci.setup.prompts import confirm, prompt
from localci.setup.runner import CommandPlan
from localci.setup.targets import target_for_name

# When dashboard_auth_supported() is false, MYCI_AUTH hooks in auth_gate apply instead.


def _maybe_install_packages(plan: CommandPlan, missing: list[str], *, yes: bool) -> None:
    if not missing:
        return
    for tool in missing:
        hint = preflight.INSTALL_HINTS.get(tool, "")
        print(f"Missing {tool}. {hint}", file=sys.stderr)
    if not confirm(
        "Try to install missing packages with your system package manager?", default_yes=False, yes=yes
    ):
        raise SystemExit("Preflight failed; install prerequisites and re-run myci setup.")


def collect_config(
    checkout_root: Path,
    *,
    yes: bool = False,
    reconfigure: bool = False,
    target: str | None = None,
) -> SetupConfig:
    env = config_from_env()
    existing = load_setup_config(checkout_root)
    if existing and not reconfigure:
        if confirm("Existing setup found. Keep current settings?", default_yes=True, yes=yes):
            return existing
        if not yes and not confirm("Reconfigure now?", default_yes=True, yes=yes):
            return existing

    config = existing or SetupConfig()
    default_target = "local"
    config.target = (
        target
        or env.get("MYCI_SETUP_TARGET")
        or prompt("Deploy target (local/tailscale/fly — fly is EXPERIMENTAL)", default_target, yes=yes)
    )
    config.public_url = env.get("MYCI_SETUP_URL") or prompt(
        "Public dashboard URL (HTTPS, no trailing slash)", config.public_url, yes=yes
    )
    config.tailscale_login = env.get("MYCI_TAILSCALE_LOGIN") or prompt(
        "Tailscale login allowed to open the dashboard (when login is off)", config.tailscale_login, yes=yes
    )
    config.host_label = env.get("MYCI_HOST_LABEL") or prompt(
        "Worker display label", config.host_label, yes=yes
    )

    watch = env.get("MYCI_WATCH_REPOS")
    if watch:
        config.watch_repos = parse_watch_repos(watch)
    elif not yes:
        raw = prompt("Repositories to watch (comma-separated owner/repo, optional)", "", yes=False)
        config.watch_repos = parse_watch_repos(raw)

    if config.target == "tailscale":
        exposure = env.get("MYCI_TAILSCALE_EXPOSURE") or prompt(
            "Tailscale exposure: 'serve' (tailnet) or 'funnel' (public)", config.tailscale_exposure, yes=yes
        )
        if exposure in {"serve", "funnel"}:
            config.tailscale_exposure = exposure

    build = env.get("MYCI_BUILD_REVIEW", "")
    if build:
        config.build_review_image = build.lower() not in {"0", "false", "no", "off"}
    elif not yes:
        config.build_review_image = confirm(
            "Build the mergeCraft review image now?", default_yes=True, yes=False
        )

    webhooks_flag = env.get("MYCI_CONFIGURE_WEBHOOKS", "")
    if webhooks_flag:
        config.configure_webhooks = webhooks_flag.lower() in {"1", "true", "yes", "on"}
    elif config.watch_repos:
        config.configure_webhooks = confirm(
            "Create or update GitHub webhooks for the listed repositories? "
            "(optional; polling remains the default sync path)",
            default_yes=False,
            yes=yes,
        )

    return config


def run_setup(
    checkout_root: Path,
    *,
    yes: bool = False,
    dry_run: bool = False,
    reconfigure: bool = False,
    target: str | None = None,
    skip_deploy: bool = False,
    accept_experimental: bool = False,
    accept_public_funnel: bool = False,
) -> CommandPlan:
    plan = CommandPlan(dry_run=dry_run)
    config = collect_config(checkout_root, yes=yes, reconfigure=reconfigure, target=target)

    check = preflight.run_preflight(plan, target=config.target)
    if not check.ok:
        _maybe_install_packages(plan, check.missing, yes=yes)
        check = preflight.run_preflight(plan, target=config.target)
    if not check.ok:
        for tool in check.missing:
            print(f"Still missing {tool}: {check.hints.get(tool, '')}", file=sys.stderr)
        raise SystemExit(1)
    for note in check.notes:
        print(note)

    if not gh_auth.gh_auth_status(plan):
        if yes:
            raise SystemExit("GitHub CLI is not authenticated; run gh auth login interactively first.")
        gh_auth.gh_auth_login_interactive(plan)
    gh_auth.write_github_token(plan, checkout_root)

    ensure_webhook_secret(checkout_root, config)
    write_env_file(checkout_root, config)
    save_setup_config(checkout_root, config)

    if config.configure_webhooks and config.watch_repos:
        webhooks.configure_webhooks(plan, config, checkout_root)
        save_setup_config(checkout_root, config)

    gate_tailscale_exposure(
        checkout_root,
        config,
        yes=yes,
        accept_public_funnel=accept_public_funnel,
    )

    if not skip_deploy:
        if config.target == "fly":
            gate_fly_deploy(yes=yes, accept_experimental=accept_experimental)
        deploy_target = target_for_name(config.target)
        for line in deploy_target.deploy(plan, checkout_root, config):
            print(line)

    print("Setup finished.")
    if dry_run:
        print("Dry-run command plan:")
        print(plan.format_plan())
    return plan


# Re-export for tests that imported private helpers.
_confirm = confirm
_prompt = prompt
