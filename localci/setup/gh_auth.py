"""GitHub CLI authentication for setup (mirrors login.sh without echoing tokens)."""

from __future__ import annotations

import os
from pathlib import Path

from localci.setup.redact import redact
from localci.setup.runner import CommandPlan

# Classic PAT scopes my-ci needs during setup and operation.
GH_LOGIN_SCOPES = "repo,read:org,workflow"
SCOPE_NOTES = {
    "repo": "Read and write pull requests, commit statuses, comments, merges, and repository contents.",
    "read:org": "List organization repositories when choosing what to watch during setup.",
    "workflow": "Read and cancel GitHub Actions workflow runs when optional PR pause includes Actions.",
}


def gh_auth_status(plan: CommandPlan, *, hostname: str = "github.com") -> bool:
    result = plan.run(["gh", "auth", "status", "--hostname", hostname], check=False)
    return result.returncode == 0


def gh_auth_login_interactive(plan: CommandPlan, *, hostname: str = "github.com") -> None:
    if plan.dry_run:
        plan.run(
            [
                "gh",
                "auth",
                "login",
                "--hostname",
                hostname,
                "--git-protocol",
                "https",
                "--web",
                "--scopes",
                GH_LOGIN_SCOPES,
            ]
        )
        return
    plan.run(
        [
            "gh",
            "auth",
            "login",
            "--hostname",
            hostname,
            "--git-protocol",
            "https",
            "--web",
            "--scopes",
            GH_LOGIN_SCOPES,
        ],
        check=True,
    )


def write_github_token(
    plan: CommandPlan,
    checkout_root: Path,
    *,
    hostname: str = "github.com",
) -> Path:
    """Refresh runtime/github-token with mode 0600; never log the token."""
    runtime = checkout_root / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    token_path = runtime / "github-token"
    new_path = runtime / "github-token.new"
    if plan.dry_run:
        plan.run(["gh", "auth", "token", "--hostname", hostname])
        plan.run(["chmod", "600", str(token_path)])
        return token_path

    result = plan.run(["gh", "auth", "token", "--hostname", hostname], check=True)
    token = result.stdout.strip()
    if not token:
        raise RuntimeError("GitHub token was empty after login")
    old_umask = os.umask(0o077)
    try:
        new_path.write_text(token + "\n", encoding="utf-8")
        new_path.replace(token_path)
        token_path.chmod(0o600)
    finally:
        os.umask(old_umask)
    if new_path.exists():
        new_path.unlink()
    return token_path


def gh_api_json(plan: CommandPlan, api_path: str) -> str:
    result = plan.run(["gh", "api", api_path], check=True)
    return result.stdout


def log_safe(stderr: str, secrets: tuple[str, ...] = ()) -> str:
    return redact(stderr, secrets)
