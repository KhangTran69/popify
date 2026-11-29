"""Verified recovery dependency planning and reversible redundant-copy quarantine.

The inventory is explicitly supplied by the custodian and is not proof of
global completeness. No deletion, shared WAL pruning or key retirement occurs.
"""
import argparse
import json
import os
import re
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path

from scripts.archive_custody import private_dir, require_same_directory, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.recovery_chain import load_private, valid_digest, verify_set

MAX_INVENTORY = 256 * 1024
MAX_SETS = 32
MAX_COPIES = 8
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
KEY = re.compile(r"[0-9A-F]{40}")


def read_inventory(path):
    path = Path(path)
    private_dir(path.parent)
    data = load_private(path, MAX_INVENTORY)
    if (not isinstance(data, dict) or set(data) != {"version", "sets"}
            or type(data["version"]) is not int or data["version"] != 1
            or not isinstance(data["sets"], list) or not 1 <= len(data["sets"]) <= MAX_SETS):
        raise ValueError("Invalid recovery inventory")
    ids, paths = set(), set()
    for item in data["sets"]:
        if (not isinstance(item, dict) or set(item) != {"id", "catalog_sha256", "copies"}
                or not isinstance(item["id"], str) or not NAME.fullmatch(item["id"]) or item["id"] in ids
                or not valid_digest(item["catalog_sha256"]) or not isinstance(item["copies"], list)
                or not 1 <= len(item["copies"]) <= MAX_COPIES):
            raise ValueError("Invalid recovery inventory entry")
        ids.add(item["id"])
        for value in item["copies"]:
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError("Invalid recovery copy locator")
            copy = Path(value)
            if not copy.is_absolute() or copy != copy.resolve() or not NAME.fullmatch(copy.name) or copy in paths:
                raise ValueError("Duplicate or noncanonical recovery copy")
            if any(copy in prior.parents or prior in copy.parents for prior in paths):
                raise ValueError("Nested recovery copies are not supported")
            paths.add(copy)
    return data["sets"]


def dependencies(entries, *, require_distinct_device=True):
    """Verify registered copies and detect divergent archive identities.

    Different ciphertext encryptions of the same WAL are allowed; the same
    cluster and WAL filename may never claim different plaintext bytes.
    """
    key_sets, wal_sets, base_sets = defaultdict(set), defaultdict(set), defaultdict(set)
    source_hashes = {}
    rows = []
    for item in entries:
        catalog = None
        devices, identities = set(), set()
        for value in item["copies"]:
            path = Path(value)
            info = private_dir(path)
            identity = (info.st_dev, info.st_ino)
            if identity in identities:
                raise ValueError("Recovery copies alias the same directory")
            identities.add(identity)
            devices.add(info.st_dev)
            actual = verify_set(path, item["catalog_sha256"])
            if catalog is not None and actual != catalog:
                raise ValueError("Conflicting recovery copy")
            catalog = actual
        if catalog is None:
            raise ValueError("Missing recovery copy")
        set_id = item["id"]
        key_sets[catalog["base_recipient"]].add(set_id)
        base_sets[(catalog["cluster"], catalog["base"]["sha256"])].add(set_id)
        for wal in catalog["wal"]:
            key_sets[wal["recipient"]].add(set_id)
            identity = (catalog["cluster"], wal["name"])
            if identity in source_hashes and source_hashes[identity] != wal["source"]:
                raise ValueError("Conflicting WAL identity across registered recovery sets")
            source_hashes[identity] = wal["source"]
            wal_sets[identity].add(set_id)
        rows.append({"id": set_id, "verified_copies": len(identities), "independent_devices": len(devices),
                     "redundant": len(devices if require_distinct_device else identities) >= 2,
                     "target_timeline": catalog.get("target_timeline", catalog["timeline"]),
                     "required_recipients": len({catalog["base_recipient"], *(wal["recipient"] for wal in catalog["wal"])})})
    return rows, key_sets, wal_sets, base_sets


def plan(entries, *, candidate_key=None, require_distinct_device=True):
    rows, keys, wal, bases = dependencies(entries, require_distinct_device=require_distinct_device)
    if candidate_key is not None and not KEY.fullmatch(candidate_key):
        raise ValueError("Invalid candidate key fingerprint")
    # Only aggregate counts leave the custodian; no paths, digests or keys.
    return {"status": "verified" if all(row["redundant"] for row in rows) else "attention",
            "sets": rows, "registered_keys": len(keys), "distinct_wal_objects": len(wal),
            "shared_wal_objects": sum(len(ids) > 1 for ids in wal.values()),
            "shared_base_objects": sum(len(ids) > 1 for ids in bases.values()),
            "candidate_key_referenced_sets": None if candidate_key is None else len(keys.get(candidate_key, set())),
            "key_retirement_authorized": False, "wal_deletion_authorized": False}


def quarantine(source, retained, expected_digest, *, apply=False, rollback=False,
               require_distinct_device=True):
    """Move one complete redundant set to a reversible private sibling name.

    No files are deleted. Both stores are locked in a stable order, and the
    survivor must verify on every invocation, including rollback and replay.
    """
    source, retained = Path(source), Path(retained)
    if (source != source.resolve() or retained != retained.resolve()
            or not NAME.fullmatch(source.name) or source.parent == retained.parent
            or not valid_digest(expected_digest)):
        raise ValueError("Invalid quarantine request")
    if source in retained.parents or retained in source.parents:
        raise ValueError("Nested recovery copies are not supported")
    source_info, retained_info = private_dir(source.parent), private_dir(retained.parent)
    if require_distinct_device and source_info.st_dev == retained_info.st_dev:
        raise ValueError("Require independently mounted retained recovery set")
    moved = source.with_name(".quarantine-" + source.name)
    with ExitStack() as locks:
        for directory in sorted((source.parent, retained.parent)):
            locks.enter_context(custody_lock(directory))
        survivor = verify_set(retained, expected_digest)
        active = source.exists() or source.is_symlink()
        inactive = moved.exists() or moved.is_symlink()
        if active == inactive:
            raise ValueError("Ambiguous recovery quarantine state")
        current = source if active else moved
        if verify_set(current, expected_digest) != survivor:
            raise ValueError("Recovery copy does not match survivor")
        if current.samefile(retained):
            raise ValueError("Recovery copy aliases survivor")
        if rollback == active:
            return {"status": "active" if active else "quarantined", "applied": False}
        if not apply:
            return {"status": "eligible_rollback" if rollback else "eligible_quarantine", "applied": False}
        require_same_directory(source.parent, source_info)
        require_same_directory(retained.parent, retained_info)
        verify_set(retained, expected_digest)
        current.rename(source if rollback else moved)
        sync_dir(source.parent)
        verify_set(source if rollback else moved, expected_digest)
        require_same_directory(source.parent, source_info)
        require_same_directory(retained.parent, retained_info)
        return {"status": "active" if rollback else "quarantined", "applied": True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    listing = sub.add_parser("plan")
    listing.add_argument("inventory")
    listing.add_argument("--candidate-key")
    move = sub.add_parser("quarantine")
    move.add_argument("source")
    move.add_argument("retained")
    move.add_argument("--expected-sha256", required=True)
    move.add_argument("--apply", action="store_true")
    move.add_argument("--rollback", action="store_true")
    move.add_argument("--confirm-approved-retention", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "quarantine" and args.apply and not args.confirm_approved_retention:
        parser.error("Applying quarantine or rollback requires approved retention confirmation")
    try:
        if args.mode == "plan":
            result = plan(read_inventory(args.inventory), candidate_key=args.candidate_key)
        else:
            result = quarantine(args.source, args.retained, args.expected_sha256, apply=args.apply,
                                rollback=args.rollback)
        print(json.dumps(result, sort_keys=True))
        return 2 if result["status"] == "attention" else 0
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable", "detail": "Recovery retention check failed; preserve all sets and keys."}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
