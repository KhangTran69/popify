"""Preview or explicitly authorize managed session revocation for trusted maintenance."""

import argparse
import json

from app.config import settings
from app.db import SessionLocal
from app.identity import revoke_all_operator_sessions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reason", choices=("policy_change", "security_incident"), required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-approved-session-revocation", action="store_true")
    args = parser.parse_args(argv)
    if args.apply != args.confirm_approved_session_revocation:
        parser.error("Applying session revocation requires explicit approval confirmation")
    if not settings.managed_identity or settings.preview_mode:
        parser.error("Managed identity maintenance requires a non-preview managed environment")
    with SessionLocal() as db:
        result = revoke_all_operator_sessions(db, reason=args.reason, apply=args.apply)
    print(json.dumps({"mode": "applied" if args.apply else "dry_run", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
