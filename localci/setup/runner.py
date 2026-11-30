"""Subprocess runner with dry-run command recording."""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass, field


@dataclass
class CommandPlan:
    """Recorded shell commands for tests and ``--dry-run``."""

    commands: list[list[str]] = field(default_factory=list)
    dry_run: bool = False

    def run(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        if self.dry_run:
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.run(
            args,
            cwd=cwd,
            env=env,
            input=input_text,
            text=True,
            capture_output=True,
            check=check,
        )

    def format_plan(self) -> str:
        return "\n".join(shlex.join(cmd) for cmd in self.commands)
