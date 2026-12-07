from __future__ import annotations

from pathlib import Path

from localci.setup.config import SetupConfig
from localci.setup.runner import CommandPlan
from localci.setup.targets.base import DeployTarget
from localci.setup.targets.local import LocalTarget


class TailscaleTarget(DeployTarget):
    name = "tailscale"

    def deploy(self, plan: CommandPlan, checkout_root: Path, config: SetupConfig) -> list[str]:
        lines = LocalTarget().deploy(plan, checkout_root, config)
        port = config.tailscale_https_port()
        if config.tailscale_exposure == "funnel":
            plan.run(
                ["tailscale", "funnel", "--bg", f"--https={port}", "http://127.0.0.1:8787"],
            )
            lines.append(
                f"Tailscale Funnel exposes the dashboard on port {port} with a public HTTPS URL "
                "(public internet exposure; polling does not need it)."
            )
        else:
            plan.run(
                ["tailscale", "serve", "--bg", f"--https={port}", "http://127.0.0.1:8787"],
            )
            lines.append(
                f"Tailscale Serve exposes the dashboard on your tailnet at port {port} "
                "(private; polling needs no inbound access)."
            )
        lines.append("Tailscale ACLs were not modified.")
        return lines
