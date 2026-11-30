"""Re-run preflight and health checks."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from localci.setup import gh_auth, preflight
from localci.setup.config import load_setup_config
from localci.setup.runner import CommandPlan


def run_doctor(checkout_root: Path, *, dry_run: bool = False) -> bool:
    plan = CommandPlan(dry_run=dry_run)
    config = load_setup_config(checkout_root)
    target = config.target if config else "local"
    check = preflight.run_preflight(plan, target=target)
    ok = check.ok and gh_auth.gh_auth_status(plan)

    token_path = checkout_root / "runtime" / "github-token"
    if ok and token_path.is_file() and token_path.stat().st_mode & 0o777 != 0o600:
        print("Warning: runtime/github-token should be mode 0600.", file=sys.stderr)

    if shutil.which("docker"):
        plan.run(
            ["docker", "compose", "ps", "--status", "running"],
            cwd=str(checkout_root),
            check=False,
        )

    if not ok:
        for tool in check.missing:
            print(f"Missing {tool}: {check.hints.get(tool, '')}")
        if not gh_auth.gh_auth_status(plan):
            print("GitHub CLI is not authenticated.")
    return ok
