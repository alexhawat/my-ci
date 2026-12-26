"""Offline recovery of GitHub identities after upgrading from login-only accounts."""

import argparse
from contextlib import closing
from pathlib import Path

from localci.auth_store import AuthStore
from localci.store import Store


def main(args: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    relink = actions.add_parser("relink")
    relink.add_argument("user_id")
    relink.add_argument("--verified-github-id", type=int, required=True)
    options = parser.parse_args(args)
    if not options.database.is_file():
        parser.error("Expected an existing dashboard database")
    with closing(Store(options.database)) as store:
        if options.action == "list":
            for row in store.rows(
                "SELECT id,github_login FROM auth_users WHERE provider='github' AND provider_id IS NULL"
            ):
                print(row["id"], ascii(row["github_login"]))
            return
        try:
            AuthStore(store).relink_github_user(options.user_id, options.verified_github_id)
        except ValueError as exc:
            parser.error(str(exc))


if __name__ == "__main__":
    main()
