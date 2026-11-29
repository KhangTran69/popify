"""Independent recovery-set integrity/redundancy check and private health receipt.

Run from a trusted host scheduler outside the database/n8n workers. The
receipt contains aggregate status only, never paths, digests or key identities.
"""
import argparse
import json
import os
import time
from pathlib import Path

from scripts.archive_custody import private_dir, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.recovery_chain import load_private, verify_set, write_private

RECEIPT_LIMIT = 4096
MAX_EPOCH = 2**53 - 1


def valid_epoch(value):
    return type(value) is int and 0 <= value <= MAX_EPOCH


def verify_rehearsal(path, digest, now, maximum_age):
    try:
        path = Path(path)
        private_dir(path.parent)
        data = load_private(path, RECEIPT_LIMIT)
    except (OSError, ValueError):
        return "unavailable"
    if (not isinstance(data, dict) or set(data) != {"version", "catalog_sha256", "completed_at_epoch", "status", "duration_seconds"}
            or type(data["version"]) is not int or data["version"] != 1
            or data["catalog_sha256"] != digest or not valid_epoch(data["completed_at_epoch"])
            or not valid_epoch(data["duration_seconds"]) or data["status"] not in ("passed", "failed")):
        return "unavailable"
    age = now - data["completed_at_epoch"]
    if age < 0 or age > maximum_age:
        return "unavailable"
    return data["status"]


def assess(primary, secondary, digest, rehearsal, *, maximum_rehearsal_age, now=None,
           require_distinct_device=True):
    now = int(time.time()) if now is None else now
    if not valid_epoch(now) or not 60 <= maximum_rehearsal_age <= 366 * 86400:
        raise ValueError("Invalid recovery check time or age threshold")
    primary, secondary = Path(primary), Path(secondary)
    status = {"version": 1, "checked_at_epoch": now, "integrity": "failed",
              "redundancy": "failed", "rehearsal": "unavailable"}
    try:
        catalog = verify_set(primary, digest)
    except (OSError, ValueError):
        pass
    else:
        status["integrity"] = "verified"
        try:
            if (primary.resolve() == secondary.resolve()
                    or (require_distinct_device and private_dir(primary).st_dev == private_dir(secondary).st_dev)
                    or verify_set(secondary, digest) != catalog):
                raise ValueError("Recovery copy is not independently verified")
        except (OSError, ValueError):
            pass
        else:
            status["redundancy"] = "verified"
    status["rehearsal"] = verify_rehearsal(rehearsal, digest, now, maximum_rehearsal_age)
    return status


def validate_receipt(data):
    if (not isinstance(data, dict)
            or set(data) != {"version", "checked_at_epoch", "integrity", "redundancy", "rehearsal"}
            or type(data["version"]) is not int or data["version"] != 1
            or not valid_epoch(data["checked_at_epoch"])
            or data["integrity"] not in ("verified", "failed")
            or data["redundancy"] not in ("verified", "failed")
            or data["rehearsal"] not in ("passed", "failed", "unavailable")
            or (data["integrity"] == "failed" and data["redundancy"] == "verified")):
        raise ValueError("Invalid recovery health receipt")
    return data


def publish(path, primary, secondary, digest, rehearsal, *, maximum_rehearsal_age,
            now=None, require_distinct_device=True):
    path = Path(path)
    private_dir(path.parent)
    # Separate private health directory. One check at a time, including slow
    # verification; monitor reads the last atomic receipt without this lock.
    with custody_lock(path.parent):
        if path.exists() or path.is_symlink():
            validate_receipt(load_private(path, RECEIPT_LIMIT))
        result = assess(primary, secondary, digest, rehearsal,
                        maximum_rehearsal_age=maximum_rehearsal_age, now=now,
                        require_distinct_device=require_distinct_device)
        # Use a uniquely named private directory so crash remnants cannot
        # overwrite a prior receipt or be interpreted as a health result.
        import tempfile

        with tempfile.TemporaryDirectory(prefix=".health-", dir=path.parent) as temporary:
            candidate = Path(temporary) / "receipt.json"
            write_private(candidate, validate_receipt(result))
            os.replace(candidate, path)
            sync_dir(path.parent)
        return result


def read_status(path, now, maximum_age):
    try:
        path = Path(path)
        private_dir(path.parent)
        status = validate_receipt(load_private(path, RECEIPT_LIMIT))
        age = now - status["checked_at_epoch"]
        if age < 0 or age > maximum_age:
            raise ValueError("Recovery health receipt is stale")
    except (OSError, ValueError):
        return None
    return {**status, "age_seconds": age}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("primary")
    parser.add_argument("secondary")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--rehearsal-file", required=True)
    parser.add_argument("--status-file", required=True)
    parser.add_argument("--max-rehearsal-age-seconds", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        result = publish(args.status_file, args.primary, args.secondary, args.expected_sha256,
                         args.rehearsal_file, maximum_rehearsal_age=args.max_rehearsal_age_seconds)
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable", "detail": "Recovery health check could not publish private status."}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if (result["integrity"], result["redundancy"], result["rehearsal"]) == ("verified", "verified", "passed") else 2


if __name__ == "__main__":
    raise SystemExit(main())
