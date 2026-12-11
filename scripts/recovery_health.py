"""Independent recovery-set integrity/redundancy check and private health receipt.

Run from a trusted host scheduler outside the database/n8n workers. The
receipt contains aggregate status only, never paths, digests or key identities.
"""

import argparse
import json
import os
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from scripts.archive_custody import (
    fingerprint,
    private_dir,
    private_reader,
    sync_dir,
    validate_json_depth,
    verify_ciphertext_stream,
)
from scripts.archive_lifecycle import custody_lock
from scripts.local_evidence import read_bounded
from scripts.recovery_binding import generation_binding, public_status, require_binding
from scripts.recovery_chain import (
    load_private,
    unique_json,
    valid_digest,
    verify_set,
    write_private,
)
from scripts.recovery_objectives import evaluate

RECEIPT_LIMIT = 4096
MAX_EPOCH = 2**53 - 1


def valid_epoch(value):
    return type(value) is int and 0 <= value <= MAX_EPOCH


def read_witness(path):
    def parse(raw):
        try:
            return validate_json_depth(unique_json(raw))
        except RecursionError:
            raise ValueError("Recovery witness nesting exceeds parser limit") from None

    return read_bounded(path, RECEIPT_LIMIT, parse, private=True)


def verify_rehearsal(path, digest, now, maximum_age):
    try:
        data = read_witness(path)
    except (OSError, ValueError):
        return "unavailable"
    if (
        not isinstance(data, dict)
        or set(data)
        != {"version", "catalog_sha256", "completed_at_epoch", "status", "duration_seconds"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["catalog_sha256"] != digest
        or not valid_epoch(data["completed_at_epoch"])
        or not valid_epoch(data["duration_seconds"])
        or data["status"] not in ("passed", "failed")
    ):
        return "unavailable"
    age = now - data["completed_at_epoch"]
    if age < 0 or age > maximum_age:
        return "unavailable"
    return data["status"]


def measured_rehearsal_details(path, digest, now, maximum_age, *, allow_synthetic=False):
    """Check the exact-generation chronology and original objectives, not a pass label."""
    try:
        data = read_witness(path)
        if (
            not isinstance(data, dict)
            or set(data)
            != {
                "version",
                "catalog_sha256",
                "scope",
                "last_verified_epoch",
                "loss_epoch",
                "restored_epoch",
                "status",
            }
            or type(data["version"]) is not int
            or data["version"] != 2
            or data["catalog_sha256"] != digest
            or data["scope"] not in ("synthetic", "operator_supplied")
            or (data["scope"] == "synthetic" and not allow_synthetic)
            or data["status"] not in ("passed", "failed")
            or not valid_epoch(data["restored_epoch"])
            or not 0 <= now - data["restored_epoch"] <= maximum_age
        ):
            raise ValueError("Invalid measured rehearsal")
        report = evaluate(
            scope=data["scope"],
            last_verified_epoch=data["last_verified_epoch"],
            loss_epoch=data["loss_epoch"],
            restored_epoch=data["restored_epoch"],
        )
        passed = (
            data["status"] == "passed"
            and report["point_age_within_rpo_limit"]
            and report["duration_within_rto_limit"]
        )
        deadline = min(MAX_EPOCH, data["restored_epoch"] + maximum_age)
        return data["scope"], "passed" if passed else "failed", deadline
    except (OSError, ValueError):
        return "unavailable", "unavailable", None


def measured_rehearsal(path, digest, now, maximum_age, *, allow_synthetic=False):
    return measured_rehearsal_details(
        path, digest, now, maximum_age, allow_synthetic=allow_synthetic
    )[:2]


def validate_rehearsal_deadline(data):
    if data["version"] not in (5, 6):
        return
    deadline = data["rehearsal_valid_until_epoch"]
    if data["rehearsal_scope"] == "unavailable":
        if deadline is not None:
            raise ValueError("Unavailable rehearsal cannot have a validity deadline")
    elif not valid_epoch(deadline) or not (
        data["checked_at_epoch"] <= deadline <= data["checked_at_epoch"] + 366 * 86400
    ):
        raise ValueError("Invalid recovery rehearsal validity deadline")


def project_rehearsal_freshness(data, now):
    """A fresh receipt cannot extend the life of the underlying rehearsal."""
    projected = public_status(data)
    deadline = projected.get("rehearsal_valid_until_epoch")
    if deadline is not None and now > deadline:
        projected.update(rehearsal="unavailable", rehearsal_scope="unavailable")
    return projected


def check_key_usability(root, catalog, digest, keyring, *, budget_seconds=900):
    """Decrypt every expected object to a discard sink in the custodian only.

    This checks actual authenticated decryption, not mere key fingerprints.
    It does not replace a full PostgreSQL restore rehearsal.
    """
    keyring = Path(keyring)
    private_dir(keyring)
    if not 1 <= budget_seconds <= 3600:
        raise ValueError("Invalid recovery-key check budget")
    deadline = time.monotonic() + budget_seconds
    objects = [
        (root / "base.gpg", catalog["base"]),
        *(
            (root / "wal" / item["name"] / "segment.gpg", item["ciphertext"])
            for item in catalog["wal"]
        ),
    ]
    for path, expected in objects:
        with private_reader(path) as (source, before):
            verify_ciphertext_stream(source, before, expected, deadline=deadline)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Recovery-key check budget exhausted")
            subprocess.run(
                [
                    "gpg",
                    "--homedir",
                    str(keyring),
                    "--batch",
                    "--no-tty",
                    "--pinentry-mode",
                    "error",
                    "--no-auto-key-retrieve",
                    "--decrypt",
                ],
                stdin=source,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=remaining,
            )
            if fingerprint(os.fstat(source.fileno())) != fingerprint(before):
                raise ValueError("Recovery ciphertext changed during key check")
    if verify_set(root, digest) != catalog:
        raise ValueError("Recovery set changed during key check")
    if time.monotonic() >= deadline:
        raise TimeoutError("Recovery-key check budget exhausted")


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
    require_measured_rehearsal=False,
    allow_synthetic=False,
):
    now = int(time.time()) if now is None else now
    if (
        not valid_epoch(now)
        or type(maximum_rehearsal_age) is not int
        or not 60 <= maximum_rehearsal_age <= 366 * 86400
    ):
        raise ValueError("Invalid recovery check time or age threshold")
    primary, secondary = Path(primary), Path(secondary)
    status = {
        "version": 1,
        "checked_at_epoch": now,
        "integrity": "failed",
        "redundancy": "failed",
        "rehearsal": "unavailable",
    }
    try:
        catalog = verify_set(primary, digest)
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
                or verify_set(secondary, digest) != catalog
            ):
                raise ValueError("Recovery copy is not independently verified")
        except (OSError, ValueError):
            pass
        else:
            status["redundancy"] = "verified"
    status["rehearsal"] = verify_rehearsal(rehearsal, digest, now, maximum_rehearsal_age)
    if keyring is not None:
        status.update({"version": 2, "key_usability": "unavailable"})
        if status["integrity"] == "verified":
            try:
                check_key_usability(
                    primary, catalog, digest, keyring, budget_seconds=key_check_budget
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                status["key_usability"] = "failed"
            else:
                status["key_usability"] = "verified"
    if require_measured_rehearsal:
        scope, outcome, deadline = measured_rehearsal_details(
            rehearsal, digest, now, maximum_rehearsal_age, allow_synthetic=allow_synthetic
        )
        status.setdefault("key_usability", "unavailable")
        status.update(
            version=5,
            rehearsal_scope=scope,
            rehearsal=outcome,
            rehearsal_valid_until_epoch=deadline,
        )
    return status


def validate_receipt(data):
    fields = {"version", "checked_at_epoch", "integrity", "redundancy", "rehearsal"}
    if isinstance(data, dict) and data.get("version") in (2, 3, 4, 5, 6):
        fields.add("key_usability")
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
        or (data["integrity"] == "failed" and data["redundancy"] == "verified")
        or (
            data["version"] in (2, 3, 4, 5, 6)
            and (
                data["key_usability"] not in ("verified", "failed", "unavailable")
                or (data["integrity"] == "failed" and data["key_usability"] != "unavailable")
            )
        )
    ):
        raise ValueError("Invalid recovery health receipt")
    if data["version"] in (3, 4, 5, 6) and (
        data["rehearsal_scope"] not in ("synthetic", "operator_supplied", "unavailable")
        or ((data["rehearsal_scope"] == "unavailable") != (data["rehearsal"] == "unavailable"))
    ):
        raise ValueError("Invalid measured PostgreSQL rehearsal scope")
    if data["version"] in (4, 6) and not valid_digest(data["generation_binding"]):
        raise ValueError("Invalid recovery generation binding")
    validate_rehearsal_deadline(data)
    return data


def protect_health_destination(path, *, roots, inputs):
    """Never publish mutable health output inside protected evidence or over an input."""
    target = Path(path).resolve()
    if (
        target.name == ".lifecycle.lock"
        or any(target.is_relative_to(Path(root).resolve()) for root in roots if root is not None)
        or any(target == Path(source).resolve() for source in inputs if source is not None)
    ):
        raise ValueError("Health output must be separate from recovery evidence and keys")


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
    require_measured_rehearsal=False,
    allow_synthetic=False,
    binding_key_file=None,
):
    path, primary, secondary = Path(path), Path(primary), Path(secondary)
    protect_health_destination(
        path, roots=(primary, secondary, keyring), inputs=(rehearsal, binding_key_file)
    )
    binding = None
    if binding_key_file is not None:
        if not require_measured_rehearsal:
            raise ValueError("Bound generation requires measured rehearsal mode")
        binding = generation_binding(binding_key_file, "postgres", digest)
    private_dir(path.parent)
    # Use the same ordered custody locks as full-stack health and lifecycle
    # changes so verification cannot race cooperative rotation or quarantine.
    parents = {path.parent.resolve(), primary.parent.resolve(), secondary.parent.resolve()}
    with ExitStack() as locks:
        for directory in sorted(parents):
            locks.enter_context(custody_lock(directory))
        previous = (
            validate_receipt(load_private(path, RECEIPT_LIMIT, single_link=True))
            if path.exists() or path.is_symlink()
            else None
        )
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
            require_measured_rehearsal=require_measured_rehearsal,
            allow_synthetic=allow_synthetic,
        )
        if binding is not None:
            result.update(version=6, generation_binding=binding)
        if previous is not None and result["checked_at_epoch"] < previous["checked_at_epoch"]:
            raise ValueError("Recovery health clock rollback")
        # Use a uniquely named private directory so crash remnants cannot
        # overwrite a prior receipt or be interpreted as a health result.
        with tempfile.TemporaryDirectory(prefix=".health-", dir=path.parent) as temporary:
            candidate = Path(temporary) / "receipt.json"
            write_private(candidate, validate_receipt(result))
            os.replace(candidate, path)
            sync_dir(path.parent)
        return result


def read_status(path, now, maximum_age, *, expected_binding_file=None):
    try:
        path = Path(path)
        private_dir(path.parent)
        status = validate_receipt(load_private(path, RECEIPT_LIMIT, single_link=True))
        require_binding(status, expected_binding_file)
        age = now - status["checked_at_epoch"]
        if age < 0 or age > maximum_age:
            raise ValueError("Recovery health receipt is stale")
    except (OSError, ValueError):
        return None
    return {**project_rehearsal_freshness(status, now), "age_seconds": age}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("primary")
    parser.add_argument("secondary")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--rehearsal-file", required=True)
    parser.add_argument("--status-file", required=True)
    parser.add_argument("--max-rehearsal-age-seconds", type=int, required=True)
    parser.add_argument(
        "--recovery-keyring", help="independent custodian only; never on the API/worker host"
    )
    parser.add_argument("--key-check-budget-seconds", type=int, default=900)
    parser.add_argument("--require-measured-rehearsal", action="store_true")
    parser.add_argument("--generation-binding-key-file", help="private custodian binding key")
    args = parser.parse_args(argv)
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
            require_measured_rehearsal=args.require_measured_rehearsal,
            binding_key_file=args.generation_binding_key_file,
        )
    except (OSError, ValueError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Recovery health check could not publish private status.",
                }
            )
        )
        return 2
    print(json.dumps(public_status(result), sort_keys=True))
    healthy = (result["integrity"], result["redundancy"], result["rehearsal"]) == (
        "verified",
        "verified",
        "passed",
    )
    return (
        0
        if healthy and (args.recovery_keyring is None or result.get("key_usability") == "verified")
        else 2
    )


if __name__ == "__main__":
    raise SystemExit(main())
