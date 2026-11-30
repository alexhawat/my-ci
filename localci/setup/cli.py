"""``myci`` command-line entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _checkout_root() -> Path:
    for directory in (Path.cwd(), *Path.cwd().parents):
        if (directory / "compose.yaml").is_file() and (directory / "pyproject.toml").is_file():
            return directory
    fallback = Path(__file__).resolve().parents[2]
    if (fallback / "compose.yaml").is_file():
        return fallback
    return Path.cwd()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="myci", description="my-ci setup and diagnostics")
    sub = parser.add_subparsers(dest="command", required=True)

    setup = sub.add_parser("setup", help="Guided first-run setup")
    setup.add_argument("--yes", action="store_true", help="Non-interactive; use env vars and defaults")
    setup.add_argument("--dry-run", action="store_true", help="Print commands without running them")
    setup.add_argument("--reconfigure", action="store_true", help="Replace existing setup config")
    setup.add_argument(
        "--target",
        choices=("local", "tailscale", "fly"),
        metavar="TARGET",
        help="Deploy target: local (Compose), tailscale (serve/funnel), or fly (EXPERIMENTAL; needs --accept-experimental with --yes)",
    )
    setup.add_argument(
        "--accept-experimental",
        action="store_true",
        help="Acknowledge Fly deploy is experimental (required with --yes --target fly)",
    )
    setup.add_argument(
        "--accept-public-funnel",
        action="store_true",
        help="Acknowledge Tailscale Funnel without dashboard login when auth support is absent (--yes)",
    )
    setup.add_argument("--skip-deploy", action="store_true", help="Only write config and auth files")

    doctor = sub.add_parser("doctor", help="Preflight and health checks")
    doctor.add_argument("--dry-run", action="store_true", help="Record checks without side effects")

    args = parser.parse_args(argv)
    root = _checkout_root()

    if args.command == "setup":
        from localci.setup.wizard import run_setup

        run_setup(
            root,
            yes=args.yes,
            dry_run=args.dry_run,
            reconfigure=args.reconfigure,
            target=args.target,
            skip_deploy=args.skip_deploy,
            accept_experimental=args.accept_experimental,
            accept_public_funnel=args.accept_public_funnel,
        )
        return 0

    if args.command == "doctor":
        from localci.setup.doctor import run_doctor

        ok = run_doctor(root, dry_run=args.dry_run)
        return 0 if ok else 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
