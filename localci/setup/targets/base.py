from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from localci.setup.config import SetupConfig
from localci.setup.runner import CommandPlan


class DeployTarget(ABC):
    name: str

    @abstractmethod
    def deploy(self, plan: CommandPlan, checkout_root: Path, config: SetupConfig) -> list[str]:
        """Run or record deployment commands; return user-facing status lines."""


def target_for_name(name: str) -> DeployTarget:
    from localci.setup.targets.fly import FlyTarget
    from localci.setup.targets.local import LocalTarget
    from localci.setup.targets.tailscale import TailscaleTarget

    targets = {"local": LocalTarget(), "tailscale": TailscaleTarget(), "fly": FlyTarget()}
    if name not in targets:
        raise ValueError(f"Unknown deploy target {name!r}; choose one of {', '.join(targets)}")
    return targets[name]
