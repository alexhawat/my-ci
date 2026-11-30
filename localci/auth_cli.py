"""Create local dashboard users when optional login is enabled."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from localci.auth_service import AuthService
from localci.controller import Controller


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage my-ci dashboard local users")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-user", help="Create a local email/password user")
    create.add_argument("--email", required=True)
    create.add_argument("--password", help="Password (prompted when omitted)")
    args = parser.parse_args()
    if not os.environ.get("MYCI_AUTH_ENABLED", "").strip():
        print("MYCI_AUTH_ENABLED is not set; optional login is off.", file=sys.stderr)
        return 1
    root = Path(os.environ.get("LOCALCI_DATA", "/data"))
    controller = Controller(root)
    service = AuthService.from_controller(controller)
    if service is None:
        print("Could not load auth configuration.", file=sys.stderr)
        return 1
    if args.command == "create-user":
        password = args.password or getpass.getpass("Password: ")
        password2 = getpass.getpass("Confirm password: ")
        if password != password2:
            print("Passwords do not match.", file=sys.stderr)
            return 1
        try:
            user = service.store.create_local_user(args.email, password)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Created user {user.email} ({user.id})")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
