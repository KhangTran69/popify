"""Bounded local evidence of completed alert receipt verification, not receiver uptime."""

from pathlib import Path

from scripts.check_operations import atomic_write, locked_state
from scripts.recovery_health import valid_epoch


def evidence_path(outbox):
    path = Path(outbox)
    return path.with_name(path.name + ".delivery.json")


def validate(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "kind", "verified_at_epoch"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["kind"] not in ("local", "https")
        or not valid_epoch(data["verified_at_epoch"])
    ):
        raise ValueError("Invalid delivery evidence")
    return data


def record(outbox, kind, now):
    receipt = validate({"version": 1, "kind": kind, "verified_at_epoch": now})
    with locked_state(evidence_path(outbox)) as (path, previous):
        if previous is not None and now < validate(previous)["verified_at_epoch"]:
            raise ValueError("Delivery evidence clock rollback")
        atomic_write(path, receipt)


def inspect(outbox, kind, now, maximum_age):
    if (
        kind not in ("local", "https")
        or not valid_epoch(now)
        or type(maximum_age) is not int
        or not 60 <= maximum_age <= 366 * 86400
    ):
        raise ValueError("Invalid required delivery evidence configuration")
    try:
        with locked_state(evidence_path(outbox)) as (_, data):
            validate(data)
        age = now - data["verified_at_epoch"]
        if age < 0 or data["kind"] != kind:
            raise ValueError("Delivery evidence does not match required scope")
    except (OSError, ValueError):
        return {"status": "unobserved", "kind": kind, "age_seconds": None}
    return {
        "status": "stale" if age > maximum_age else "observed",
        "kind": kind,
        "age_seconds": age,
    }
