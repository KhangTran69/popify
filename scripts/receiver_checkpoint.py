"""Offline inventory and isolated restore of canonical reference-receiver receipts.

This is private plaintext staging, not proof of independent offsite custody.
Capture only the opt-in reference receiver directory, under its publication lock.
Never contact a receiver, overwrite live storage, or authorize sender resumption.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from scripts.alert_receiver import FIELDS, MAX_BODY
from scripts.archive_custody import private_dir, require_same_directory, strict_json, sync_dir
from scripts.check_operations import MonitorLockBusy, exclusive_file_lock
from scripts.delivery_evidence import expected_receiver_binding, valid_binding
from scripts.local_evidence import read_private_bytes
from scripts.relay_alerts import BlockedDeliveryError, LocalReceiptSink, remote_event_bytes

MAX_RECEIPTS = 2000
MAX_SNAPSHOT_BYTES = 4_000_000
RECEIPT_NAME = re.compile(r"[0-9a-f]{32}\.json")


def canonical(value):
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode("ascii")


def validate_event(item):
    if not isinstance(item, dict) or set(item) != FIELDS:
        raise ValueError("Reference receiver receipt is not privacy-bounded")
    try:
        raw = remote_event_bytes(item)
    except BlockedDeliveryError as exc:
        raise ValueError("Invalid reference receiver event") from exc
    if item != strict_json(raw) or len(raw) > MAX_BODY:
        raise ValueError("Invalid reference receiver receipt")
    return raw


def validate_snapshot(value, expected_binding):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "receiver_binding", "captured_at_epoch", "receipts"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not valid_binding(expected_binding)
        or not valid_binding(value["receiver_binding"])
        or not hmac.compare_digest(value["receiver_binding"], expected_binding)
        or type(value["captured_at_epoch"]) is not int
        or not 0 <= value["captured_at_epoch"] <= 2**53 - 1
        or not isinstance(value["receipts"], list)
        or len(value["receipts"]) > MAX_RECEIPTS
    ):
        raise ValueError("Invalid selected receiver checkpoint")
    last = ""
    for item in value["receipts"]:
        validate_event(item)
        if item["event_id"] <= last:
            raise ValueError("Duplicate or unordered reference receiver receipt")
        last = item["event_id"]
    return value


def receipt_names(directory):
    names = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name == ".receiver.lock":
                continue
            if not RECEIPT_NAME.fullmatch(entry.name):
                # Never silently omit uncommitted or unknown storage artifacts.
                raise ValueError("Receiver contains unresolved publication or unknown files")
            names.append(entry.name)
            if len(names) > MAX_RECEIPTS:
                raise ValueError("Receiver checkpoint exceeds receipt count bound")
    return sorted(names)


@contextmanager
def locked_capture(directory, binding):
    """Keep the receiver publication lock through a coordinated operation."""
    directory = Path(directory)
    identity = private_dir(directory)
    with exclusive_file_lock(directory / ".receiver.lock", wait_seconds=0):
        require_same_directory(directory, identity)
        names = receipt_names(directory)
        receipts = []
        for name in names:
            require_same_directory(directory, identity)
            raw = read_private_bytes(directory / name, MAX_BODY)
            item = strict_json(raw)
            if validate_event(item) != raw or item["event_id"] + ".json" != name:
                raise ValueError("Receipt bytes or name do not match the canonical event")
            receipts.append(item)
        require_same_directory(directory, identity)
        if receipt_names(directory) != names:
            raise ValueError("Receipt inventory changed during checkpoint")
        value = {
            "version": 1,
            "receiver_binding": binding,
            "captured_at_epoch": int(time.time()),
            "receipts": receipts,
        }
        raw = canonical(validate_snapshot(value, binding))
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise ValueError("Receiver checkpoint exceeds byte bound")
        yield raw
        require_same_directory(directory, identity)


def capture(directory, binding):
    with locked_capture(directory, binding) as raw:
        return raw


def publish(directory, destination, binding):
    directory, target = Path(directory), Path(destination)
    parent = private_dir(target.parent)
    if target.parent.resolve() == directory.resolve():
        raise ValueError("Use private staging outside receiver storage")
    raw = capture(directory, binding)
    require_same_directory(target.parent, parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".receiver-checkpoint-", delete=False
        ) as output:
            temporary = output.name
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        require_same_directory(target.parent, parent)
        os.link(temporary, target, follow_symlinks=False)
        sync_dir(target.parent)
        require_same_directory(target.parent, parent)
    finally:
        if temporary is not None:
            require_same_directory(target.parent, parent)
            os.unlink(temporary)
            sync_dir(target.parent)
    return hashlib.sha256(raw).hexdigest()


def restore(snapshot, digest, binding, destination):
    if not valid_binding(digest):
        raise ValueError("Require the independently selected receiver checkpoint digest")
    raw = read_private_bytes(snapshot, MAX_SNAPSHOT_BYTES)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
        raise ValueError("Receiver checkpoint digest mismatch")
    value = validate_snapshot(strict_json(raw), binding)
    if raw != canonical(value):
        raise ValueError("Receiver checkpoint is not canonical")
    target = Path(destination)
    parent = private_dir(target.parent)
    with exclusive_file_lock(target.parent / ".receiver-restore.lock", wait_seconds=0):
        require_same_directory(target.parent, parent)
        if target.exists() or target.is_symlink():
            raise ValueError("Receiver restore destination must be absent")
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".receiver-restore-") as work:
            staged = Path(work) / "receipts"
            staged.mkdir(mode=0o700)
            sink = LocalReceiptSink(staged)
            for item in value["receipts"]:
                sink(item)
            names = receipt_names(staged)
            expected = [item["event_id"] + ".json" for item in value["receipts"]]
            if names != expected:
                raise ValueError("Restored receipt inventory differs")
            for item, name in zip(value["receipts"], names, strict=True):
                if read_private_bytes(staged / name, MAX_BODY) != validate_event(item):
                    raise ValueError("Restored receipt bytes differ")
            sync_dir(staged)
            require_same_directory(target.parent, parent)
            if target.exists() or target.is_symlink():
                raise ValueError("Receiver restore destination collision")
            staged.rename(target)
            sync_dir(target.parent)
            require_same_directory(target.parent, parent)
    return {
        "status": "restored_isolated",
        "receipt_count": len(value["receipts"]),
        "captured_at_epoch": value["captured_at_epoch"],
        "external_acceptance": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receiver-url-file", required=True, type=Path)
    parser.add_argument("--receiver-binding-key-file", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("capture")
    save.add_argument("directory", type=Path)
    save.add_argument("destination", type=Path)
    save.add_argument("--confirm-private-staging", action="store_true", required=True)
    recover = commands.add_parser("restore")
    recover.add_argument("snapshot", type=Path)
    recover.add_argument("destination", type=Path)
    recover.add_argument("--expected-sha256", required=True)
    recover.add_argument("--confirm-isolated", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        binding = expected_receiver_binding(args.receiver_url_file, args.receiver_binding_key_file)
        if args.command == "capture":
            result = {
                "status": "captured_private_staging",
                "sha256": publish(args.directory, args.destination, binding),
            }
        else:
            result = restore(args.snapshot, args.expected_sha256, binding, args.destination)
    except (OSError, ValueError, MonitorLockBusy):
        print(json.dumps({"status": "unavailable", "detail": "Receiver checkpoint rejected"}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
