"""Describe recovery-objective evidence without approving operational recovery."""

import argparse
import json

RPO_LIMIT_SECONDS = 24 * 3600
RTO_LIMIT_SECONDS = 4 * 3600


def evaluate(*, scope, last_verified_epoch, loss_epoch, restored_epoch):
    if scope not in ("synthetic", "operator_supplied"):
        raise ValueError("Invalid recovery evidence scope")
    if (
        any(
            type(value) is not int or not 0 <= value <= 2**53 - 1
            for value in (last_verified_epoch, loss_epoch, restored_epoch)
        )
        or not last_verified_epoch <= loss_epoch <= restored_epoch
    ):
        raise ValueError("Recovery evidence chronology is invalid")
    point_age = loss_epoch - last_verified_epoch
    outage_duration = restored_epoch - loss_epoch
    return {
        "scope": scope,
        "verified_point_age_at_loss_seconds": point_age,
        "loss_to_verified_service_seconds": outage_duration,
        "rpo_limit_seconds": RPO_LIMIT_SECONDS,
        "rto_limit_seconds": RTO_LIMIT_SECONDS,
        "point_age_within_rpo_limit": point_age <= RPO_LIMIT_SECONDS,
        "duration_within_rto_limit": outage_duration <= RTO_LIMIT_SECONDS,
        "gate_decision": "not_evaluated",
        "interpretation": (
            "Chronology only; independent custody, clock accuracy, completeness, "
            "service checks and approved recovery scope require separate evidence."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("synthetic", "operator_supplied"), required=True)
    parser.add_argument("--last-verified-epoch", type=int, required=True)
    parser.add_argument("--loss-epoch", type=int, required=True)
    parser.add_argument("--restored-epoch", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        result = evaluate(
            scope=args.scope,
            last_verified_epoch=args.last_verified_epoch,
            loss_epoch=args.loss_epoch,
            restored_epoch=args.restored_epoch,
        )
    except ValueError:
        print(json.dumps({"status": "invalid_evidence"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
