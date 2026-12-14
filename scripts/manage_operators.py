"""Provision individual operators from a trusted deployment terminal.

No password is accepted on the command line or printed.
"""

import argparse
import getpass

from app.db import SessionLocal
from app.identity import ROLES, manage_account


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("create", "password", "role", "disable", "enable", "revoke")
    )
    parser.add_argument("username")
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument(
        "--confirm-last-admin-lockout",
        action="store_true",
        help="Emergency only: explicitly confirm removal of the last active administrator.",
    )
    args = parser.parse_args()
    if args.action in ("create", "role") and not args.role:
        parser.error("--role is required")
    if args.confirm_last_admin_lockout and not (
        args.action == "disable" or (args.action == "role" and args.role != "admin")
    ):
        parser.error("Last-admin lockout confirmation applies only to disable or demotion")
    password = None
    if args.action in ("create", "password"):
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Confirm password: "):
            parser.error("Passwords do not match")
    with SessionLocal() as db:
        try:
            manage_account(
                db,
                args.username,
                args.action,
                role=args.role,
                password=password,
                preserve_active_admin=not args.confirm_last_admin_lockout,
            )
        except ValueError as exc:
            parser.error(str(exc))
    print("Operator account updated; existing sessions revoked.")


if __name__ == "__main__":
    main()
