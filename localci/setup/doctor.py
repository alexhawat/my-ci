"""Re-run preflight and health checks."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from localci.setup import gh_auth, preflight
from localci.setup.config import load_setup_config
from localci.setup.runner import CommandPlan

EDITOR_HELP = {
    "not-running": "Start it with docker compose --profile mergecraft up -d editor",
    "image-too-old": "Rebuild it with scripts/build_review.sh, then start the editor service",
    "contract-mismatch": "Update my-ci, or rebuild the review image, so that they match",
}


def _editor_row(plan: CommandPlan, checkout_root: Path) -> str:
    """One line for the editor; it never changes the doctor's verdict (spec §5.3)."""
    result = plan.run(
        ["docker", "compose", "exec", "-T", "app", "python", "-m", "localci.editor_proxy", "--state"],
        cwd=str(checkout_root),
        check=False,
    )
    line = next((row for row in reversed(result.stdout.splitlines()) if row.strip()), "")
    try:
        payload = json.loads(line)
    except ValueError:
        return "mergeCraft editor: unknown (the state command gave no answer)"
    if not isinstance(payload, dict):
        return "mergeCraft editor: unknown (the state command gave no answer)"
    if not payload.get("addon"):
        return "mergeCraft editor: off (the mergeCraft add-on is off)"
    state = str(payload.get("state") or "unknown")
    if state == "ready":
        return "mergeCraft editor: ready"
    help_text = EDITOR_HELP.get(state, str(payload.get("detail") or ""))
    return f"mergeCraft editor: {state}. {help_text}".rstrip()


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
        print(_editor_row(plan, checkout_root))

    if not ok:
        for tool in check.missing:
            print(f"Missing {tool}: {check.hints.get(tool, '')}")
        if not gh_auth.gh_auth_status(plan):
            print("GitHub CLI is not authenticated.")
    return ok
