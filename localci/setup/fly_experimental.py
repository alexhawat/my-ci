"""Fly.io deploy target is experimental (no host Docker socket)."""

from __future__ import annotations

import sys

FLY_EXPERIMENTAL_HELP = (
    "EXPERIMENTAL: Fly.io deploy — stock my-ci needs the host Docker socket; "
    "Fly machines do not provide it, so CI jobs may not run."
)

FLY_CONFIRM_MESSAGE = (
    "Fly deploy is EXPERIMENTAL. Stock my-ci requires /var/run/docker.sock on the execution worker; "
    "Fly Machines do not expose it, so workflow CI jobs are unlikely to work. "
    "Continue anyway?"
)


def gate_fly_deploy(*, yes: bool, accept_experimental: bool) -> None:
    print(f"Warning: {FLY_EXPERIMENTAL_HELP}", file=sys.stderr)
    if yes:
        if not accept_experimental:
            raise SystemExit("Fly deploy with --yes requires --accept-experimental.")
        return

    from localci.setup.prompts import confirm

    if not confirm(FLY_CONFIRM_MESSAGE, default_yes=False, yes=False):
        raise SystemExit("Fly deploy cancelled.")
