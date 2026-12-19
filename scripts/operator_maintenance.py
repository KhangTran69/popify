"""Trusted, bounded operator login maintenance; dry-run by default."""

import argparse
import json

from app.config import settings
from app.db import SessionLocal
from app.identity import operator_maintenance


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pause", "resume"))
    parser.add_argument("--reason", choices=("policy_change", "security_incident"), required=True)
    parser.add_argument("--minutes", type=int)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-approved-maintenance", action="store_true")
    args = parser.parse_args(argv)
    if args.apply != args.confirm_approved_maintenance:
        parser.error("Applying maintenance requires explicit approval confirmation")
    if not settings.managed_identity or settings.preview_mode:
        parser.error("Requires a non-preview managed environment")
    try:
        with SessionLocal() as db:
            result = operator_maintenance(
                db, action=args.action, reason=args.reason, minutes=args.minutes, apply=args.apply
            )
    except ValueError:
        parser.error("Invalid maintenance operation or persisted decision")
    print(json.dumps({"mode": "applied" if args.apply else "dry_run", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
