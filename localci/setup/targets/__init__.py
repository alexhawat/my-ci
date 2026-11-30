from localci.setup.targets.base import DeployTarget, target_for_name
from localci.setup.targets.fly import FlyTarget
from localci.setup.targets.local import LocalTarget
from localci.setup.targets.tailscale import TailscaleTarget

__all__ = [
    "DeployTarget",
    "FlyTarget",
    "LocalTarget",
    "TailscaleTarget",
    "target_for_name",
]
