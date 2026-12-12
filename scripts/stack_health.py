"""Secret-free full-stack recovery health, verified on the independent custodian.

The receipt is a fresh observation, not proof of independent offsite custody
or an independently audited restore. Only an actual rehearsal supports the
optional matching rehearsal evidence. Never publish paths, digests, key IDs.
"""

import argparse
import json
import os
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from scripts.archive_custody import private_dir, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.recovery_binding import generation_binding, public_status, require_binding
from scripts.recovery_chain import load_private, valid_digest, write_private
from scripts.recovery_health import (
    measured_rehearsal_details,
    project_rehearsal_freshness,
    protect_health_destination,
    read_witness,
    valid_epoch,
    validate_rehearsal_deadline,
    verify_rehearsal,
)
from scripts.recovery_objectives import RPO_LIMIT_SECONDS
from scripts.stack_recovery import verify_stack, verify_stack_keys

RECEIPT_LIMIT = 4096


def read_point_witness(path, digest, now, *, allow_synthetic=False):
    """Bind a supplied verified PostgreSQL point time to the exact stack catalog."""
    try:
        data = read_witness(path)
        if (
            not isinstance(data, dict)
            or set(data) != {"version", "catalog_sha256", "scope", "verified_point_epoch"}
            or type(data["version"]) is not int
            or data["version"] != 1
            or data["catalog_sha256"] != digest
            or data["scope"] not in ("synthetic", "operator_supplied")
            or (data["scope"] == "synthetic" and not allow_synthetic)
            or not valid_epoch(data["verified_point_epoch"])
            or data["verified_point_epoch"] > now
        ):
            raise ValueError("Invalid recovery point witness")
        return data["scope"], now - data["verified_point_epoch"]
    except (OSError, ValueError):
        return "unavailable", None


def validate_receipt(data):
    fields = {
        "version",
        "checked_at_epoch",
        "integrity",
        "redundancy",
        "rehearsal",
        "key_usability",
    }
    if isinstance(data, dict) and data.get("version") in (2, 3, 4, 5, 6):
        fields |= {"point_scope", "point_age_seconds"}
    if isinstance(data, dict) and data.get("version") in (3, 4, 5, 6):
        fields.add("rehearsal_scope")
    if isinstance(data, dict) and data.get("version") in (4, 6):
        fields.add("generation_binding")
    if isinstance(data, dict) and data.get("version") in (5, 6):
        fields.add("rehearsal_valid_until_epoch")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or type(data["version"]) is not int
        or data["version"] not in (1, 2, 3, 4, 5, 6)
        or not valid_epoch(data["checked_at_epoch"])
        or data["integrity"] not in ("verified", "failed")
        or data["redundancy"] not in ("verified", "failed")
        or data["rehearsal"] not in ("passed", "failed", "unavailable")
        or data["key_usability"] not in ("verified", "failed", "unavailable")
        or (
            data["integrity"] == "failed"
            and (data["redundancy"] != "failed" or data["key_usability"] != "unavailable")
        )
    ):
        raise ValueError("Invalid full-stack recovery health receipt")
    if data["version"] in (2, 3, 4, 5, 6):
        scope, age = data["point_scope"], data["point_age_seconds"]
        if (
            scope not in ("synthetic", "operator_supplied", "unavailable")
            or (scope == "unavailable" and age is not None)
            or (
                scope != "unavailable"
                and (
                    not valid_epoch(age)
                    or age > data["checked_at_epoch"]
                    or data["integrity"] != "verified"
                )
            )
        ):
            raise ValueError("Invalid recovery point evidence in health receipt")
    if data["version"] in (3, 4, 5, 6) and (
        data["rehearsal_scope"] not in ("synthetic", "operator_supplied", "unavailable")
        or ((data["rehearsal_scope"] == "unavailable") != (data["rehearsal"] == "unavailable"))
    ):
        raise ValueError("Invalid measured rehearsal scope")
    if data["version"] in (4, 6) and not valid_digest(data["generation_binding"]):
        raise ValueError("Invalid recovery generation binding")
    validate_rehearsal_deadline(data)
    return data


def assess(
    primary,
    secondary,
    digest,
    rehearsal,
    *,
    maximum_rehearsal_age,
    now=None,
    require_distinct_device=True,
    keyring=None,
    key_check_budget=900,
    point_witness=None,
    allow_synthetic_point=False,
    require_measured_rehearsal=False,
):
    now = int(time.time()) if now is None else now
    if (
        not valid_epoch(now)
        or type(maximum_rehearsal_age) is not int
        or not 60 <= maximum_rehearsal_age <= 366 * 86400
    ):
        raise ValueError("Invalid full-stack health check time or age")
    primary, secondary = Path(primary), Path(secondary)
    status = {
        "version": 1,
        "checked_at_epoch": now,
        "integrity": "failed",
        "redundancy": "failed",
        "rehearsal": "unavailable",
        "key_usability": "unavailable",
    }
    try:
        catalog = verify_stack(primary, digest)
    except (OSError, ValueError):
        pass
    else:
        status["integrity"] = "verified"
        try:
            first = private_dir(primary)
            second = private_dir(secondary)
            if (
                (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)
                or (require_distinct_device and first.st_dev == second.st_dev)
                or verify_stack(secondary, digest) != catalog
            ):
                raise ValueError("Full-stack survivor is not independently verified")
        except (OSError, ValueError):
            pass
        else:
            status["redundancy"] = "verified"
        if keyring is not None:
            try:
                verify_stack_keys(primary, digest, keyring, budget_seconds=key_check_budget)
            except (OSError, ValueError, subprocess.SubprocessError):
                status["key_usability"] = "failed"
            else:
                status["key_usability"] = "verified"
    status["rehearsal"] = verify_rehearsal(rehearsal, digest, now, maximum_rehearsal_age)
    if point_witness is not None:
        scope, age = "unavailable", None
        if status["integrity"] == "verified":
            scope, age = read_point_witness(
                point_witness, digest, now, allow_synthetic=allow_synthetic_point
            )
        status.update(version=2, point_scope=scope, point_age_seconds=age)
    if require_measured_rehearsal:
        scope, outcome, deadline = measured_rehearsal_details(
            rehearsal, digest, now, maximum_rehearsal_age, allow_synthetic=allow_synthetic_point
        )
        if status["version"] == 1:
            status.update(point_scope="unavailable", point_age_seconds=None)
        status.update(
            version=5,
            rehearsal_scope=scope,
            rehearsal=outcome,
            rehearsal_valid_until_epoch=deadline,
        )
    return validate_receipt(status)


def publish(
    path,
    primary,
    secondary,
    digest,
    rehearsal,
    *,
    maximum_rehearsal_age,
    now=None,
    require_distinct_device=True,
    keyring=None,
    key_check_budget=900,
    point_witness=None,
    allow_synthetic_point=False,
    require_measured_rehearsal=False,
    binding_key_file=None,
):
    path, primary, secondary = Path(path), Path(primary), Path(secondary)
    protect_health_destination(
        path,
        roots=(primary, secondary, keyring),
        inputs=(rehearsal, point_witness, binding_key_file),
    )
    binding = None
    if binding_key_file is not None:
        if not require_measured_rehearsal:
            raise ValueError("Bound generation requires measured rehearsal mode")
        binding = generation_binding(binding_key_file, "stack", digest)
    private_dir(path.parent)
    # Same ordered custody locks as rotation/quarantine/replication. Monitoring
    # never observes a partially published or concurrently replaced generation.
    parents = {path.parent.resolve(), primary.parent.resolve(), secondary.parent.resolve()}
    with ExitStack() as locks:
        for directory in sorted(parents):
            locks.enter_context(custody_lock(directory))
        if path.exists() or path.is_symlink():
            previous = validate_receipt(load_private(path, RECEIPT_LIMIT, single_link=True))
        else:
            previous = None
        if previous is not None and previous["version"] in (4, 6) and binding is None:
            raise ValueError("Bound health receipt cannot be downgraded")
        result = assess(
            primary,
            secondary,
            digest,
            rehearsal,
            maximum_rehearsal_age=maximum_rehearsal_age,
            now=now,
            require_distinct_device=require_distinct_device,
            keyring=keyring,
            key_check_budget=key_check_budget,
            point_witness=point_witness,
            allow_synthetic_point=allow_synthetic_point,
            require_measured_rehearsal=require_measured_rehearsal,
        )
        if binding is not None:
            result.update(version=6, generation_binding=binding)
        if previous is not None and result["checked_at_epoch"] < previous["checked_at_epoch"]:
            raise ValueError("Full-stack health clock rollback")
        with tempfile.TemporaryDirectory(prefix=".stack-health-", dir=path.parent) as temporary:
            candidate = Path(temporary) / "status.json"
            write_private(candidate, result)
            os.replace(candidate, path)
            sync_dir(path.parent)
        return result


def read_status(path, now, maximum_age, *, expected_binding_file=None):
    try:
        path = Path(path)
        private_dir(path.parent)
        data = validate_receipt(load_private(path, RECEIPT_LIMIT, single_link=True))
        require_binding(data, expected_binding_file)
        age = now - data["checked_at_epoch"]
        if not 0 <= age <= maximum_age:
            raise ValueError("Full-stack health receipt is stale")
    except (OSError, ValueError):
        return None
    return {**project_rehearsal_freshness(data, now), "age_seconds": age}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("primary")
    parser.add_argument("secondary")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--rehearsal-file", required=True)
    parser.add_argument("--status-file", required=True)
    parser.add_argument("--max-rehearsal-age-seconds", type=int, required=True)
    parser.add_argument(
        "--recovery-keyring", help="isolated custodian only, never on API/n8n hosts"
    )
    parser.add_argument("--key-check-budget-seconds", type=int, default=900)
    parser.add_argument("--point-witness-file", help="private catalog-bound PostgreSQL point time")
    parser.add_argument("--require-measured-rehearsal", action="store_true")
    parser.add_argument("--generation-binding-key-file", help="private custodian binding key")
    parser.add_argument(
        "--confirm-disposable",
        action="store_true",
        help="allow same-device copies only inside explicitly disposable CI",
    )
    args = parser.parse_args(argv)
    if args.confirm_disposable and not (
        os.environ.get("CI") == "true" and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"
    ):
        parser.error("Same-device copy check is disposable CI only")
    try:
        result = publish(
            args.status_file,
            args.primary,
            args.secondary,
            args.expected_sha256,
            args.rehearsal_file,
            maximum_rehearsal_age=args.max_rehearsal_age_seconds,
            keyring=args.recovery_keyring,
            key_check_budget=args.key_check_budget_seconds,
            require_distinct_device=not args.confirm_disposable,
            point_witness=args.point_witness_file,
            allow_synthetic_point=args.confirm_disposable,
            require_measured_rehearsal=args.require_measured_rehearsal,
            binding_key_file=args.generation_binding_key_file,
        )
    except (OSError, ValueError):
        print(
            json.dumps(
                {"status": "unavailable", "detail": "No full-stack health receipt published."}
            )
        )
        return 2
    print(json.dumps(public_status(result), sort_keys=True))
    return (
        0
        if all(result[k] == "verified" for k in ("integrity", "redundancy", "key_usability"))
        and result["rehearsal"] == "passed"
        and (
            args.point_witness_file is None
            or (
                result["point_age_seconds"] is not None
                and result["point_age_seconds"] <= RPO_LIMIT_SECONDS
            )
        )
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
