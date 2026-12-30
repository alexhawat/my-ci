"""A small, redacted record of each failure that outlives the run it came from.

The execution worker is the only writer. Every text here came from CI output, check names or
an agent's summary, which a pull request's author controls: it is stored and shown as data.
"""

import os
import re

from localci.store import FAILURE_MEMORY_DAYS

SETTING = "LOCALCI_FAILURE_MEMORY_DAYS"


def retention_days() -> int:
    """How long records are kept; ``0`` turns the memory off."""
    value = os.environ.get(SETTING, str(FAILURE_MEMORY_DAYS))
    if re.fullmatch(r"[0-9]{1,4}", value) and (int(value) == 0 or 30 <= int(value) <= 1095):
        return int(value)
    raise ValueError(f"invalid {SETTING}: expected 0 or a whole number of days from 30 to 1095")
