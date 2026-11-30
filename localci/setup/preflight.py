"""Host prerequisite checks for my-ci setup."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field

from localci.setup.runner import CommandPlan

INSTALL_HINTS = {
    "docker": "Install Docker Engine: https://docs.docker.com/engine/install/",
    "compose": "Install Docker Compose v2 (docker compose) or the compose plugin.",
    "git": "Install Git: https://git-scm.com/downloads",
    "gh": "Install the GitHub CLI: https://cli.github.com/",
    "tailscale": "Install Tailscale: https://tailscale.com/download",
    "flyctl": "Install flyctl: https://fly.io/docs/hands-on/install-flyctl/",
}


@dataclass
class PreflightResult:
    ok: bool
    missing: list[str] = field(default_factory=list)
    hints: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _has_compose(plan: CommandPlan) -> bool:
    if shutil.which("docker") is None:
        return False
    result = plan.run(["docker", "compose", "version"], check=False)
    return result.returncode == 0


def run_preflight(
    plan: CommandPlan,
    *,
    target: str | None = None,
    require_github: bool = True,
) -> PreflightResult:
    missing: list[str] = []
    hints: dict[str, str] = {}

    for tool in ("git", "gh") if require_github else ("git",):
        if shutil.which(tool) is None:
            missing.append(tool)
            hints[tool] = INSTALL_HINTS[tool]

    if shutil.which("docker") is None:
        missing.append("docker")
        hints["docker"] = INSTALL_HINTS["docker"]
    elif not _has_compose(plan):
        missing.append("compose")
        hints["compose"] = INSTALL_HINTS["compose"]

    if target == "tailscale" and shutil.which("tailscale") is None:
        missing.append("tailscale")
        hints["tailscale"] = INSTALL_HINTS["tailscale"]

    if target == "fly" and shutil.which("flyctl") is None:
        missing.append("flyctl")
        hints["flyctl"] = INSTALL_HINTS["flyctl"]

    notes: list[str] = []
    if target == "local":
        notes.append(
            "GitHub webhooks need a public HTTPS URL. Use Tailscale Funnel or keep polling (default)."
        )

    return PreflightResult(ok=not missing, missing=missing, hints=hints, notes=notes)
