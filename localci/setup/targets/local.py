from __future__ import annotations

import sys
import time
from pathlib import Path

from localci.setup.config import SetupConfig
from localci.setup.runner import CommandPlan
from localci.setup.targets.base import DeployTarget

BUILD_SERVICES = ["app", "worker", "worker-image", "jobs-image"]


class LocalTarget(DeployTarget):
    name = "local"

    def deploy(self, plan: CommandPlan, checkout_root: Path, config: SetupConfig) -> list[str]:
        compose = ["docker", "compose"]
        plan.run(compose + ["--profile", "build", "build", *BUILD_SERVICES], cwd=str(checkout_root))
        if config.build_review_image:
            plan.run(["bash", "scripts/build_review.sh"], cwd=str(checkout_root))
        if not plan.dry_run:
            (checkout_root / "runtime").mkdir(parents=True, exist_ok=True)
        plan.run(
            ["docker", "image", "save", "-o", "runtime/runner-image.tar", "localci-jobs:1"],
            cwd=str(checkout_root),
        )
        plan.run(compose + ["up", "-d", "app", "worker"], cwd=str(checkout_root))

        lines = [
            "Started app and worker with Docker Compose.",
            "Dashboard listens on http://127.0.0.1:8787 (bind via Tailscale Serve or Funnel for remote access).",
        ]
        if not plan.dry_run:
            self._wait_health(plan, checkout_root)
            self._start_editor(plan, checkout_root)
            lines.append(
                f"Health check passed. Set LOCALCI_URL to your external HTTPS origin ({config.public_url!r})."
            )
        return lines

    def _start_editor(self, plan: CommandPlan, checkout_root: Path) -> None:
        """Start the optional editor only when the app reports the add-on on (D13)."""
        compose = ["docker", "compose"]
        state = plan.run(
            compose
            + ["exec", "-T", "app", "python", "-m", "localci.editor_proxy", "--state", "--require-addon"],
            cwd=str(checkout_root),
            check=False,
        )
        if state.returncode == 0:
            plan.run(
                compose + ["--profile", "mergecraft", "up", "-d", "editor"],
                cwd=str(checkout_root),
                check=False,
            )
        elif state.returncode != 3:
            print(
                "The editor state could not be read; start it with "
                "docker compose --profile mergecraft up -d editor.",
                file=sys.stderr,
            )

    def _wait_health(self, plan: CommandPlan, checkout_root: Path, attempts: int = 30) -> None:
        for _ in range(attempts):
            result = plan.run(
                [
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "app",
                    "python",
                    "-c",
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz')",
                ],
                cwd=str(checkout_root),
                check=False,
            )
            if result.returncode == 0:
                return
            time.sleep(2)
        raise RuntimeError("Timed out waiting for dashboard health check")
