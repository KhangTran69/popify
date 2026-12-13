"""Capture and restore durable alert handoff state, not external acceptance evidence.

Capture holds the relay and outbox locks. Restore creates a new private
directory only; never overlay live state or resume a scheduler automatically.
Plaintext checkpoints are private staging for separately approved encryption
and custody, not a replacement for an independently verified backup.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from pathlib import Path

from scripts.check_operations import (
    atomic_write,
    exclusive_file_lock,
    locked_state,
    private_directory,
    strict_json_loads,
    validate_outbox,
)
from scripts.delivery_evidence import validate as validate_delivery
from scripts.delivery_evidence import validate_selection
from scripts.local_evidence import read_private_bytes
from scripts.relay_alerts import retry_matches_event, retry_record

MAX_CHECKPOINT = 1_000_000
COMPANIONS = ("retry", "receiver", "delivery")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate_checkpoint(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "captured_at_epoch", "outbox", *COMPANIONS}
        or type(value["version"]) is not int
        or value["version"] != 1
        or type(value["captured_at_epoch"]) is not int
        or not 0 <= value["captured_at_epoch"] <= 2**53 - 1
    ):
        raise ValueError("Invalid alert checkpoint")
    outbox = value["outbox"]
    validate_outbox(outbox)
    selection = (
        validate_selection(value["receiver"]) if value["receiver"] is not None else None
    )
    retry = retry_record(value["retry"])
    delivery = validate_delivery(value["delivery"]) if value["delivery"] is not None else None
    if retry.get("version") == 3 and retry["receiver_binding"] != selection:
        raise ValueError("Checkpoint retry does not match receiver selection")
    if delivery and delivery["version"] == 2 and delivery["receiver_binding"] != selection:
        raise ValueError("Checkpoint delivery does not match receiver selection")
    if outbox["pending"] and retry.get("event_id") == outbox["pending"][0]["event_id"]:
        if not retry_matches_event(retry, outbox["pending"][0]):
            raise ValueError("Checkpoint retry does not match pending event")
        if selection is not None and retry.get("version") != 3:
            raise ValueError("Checkpoint has an unbound in-flight delivery")
    return value


def capture(outbox):
    path = Path(outbox)
    with exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0):
        with locked_state(path) as (_, data):
            if data is None:
                raise ValueError("No durable alert state to checkpoint")
            value = {"version": 1, "captured_at_epoch": int(time.time()), "outbox": data}
            for name in COMPANIONS:
                with locked_state(path.with_name(path.name + f".{name}.json")) as (_, item):
                    value[name] = item
            validate_checkpoint(value)
            raw = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode()
            if len(raw) > MAX_CHECKPOINT:
                raise ValueError("Alert checkpoint exceeds size limit")
            return raw


def publish_checkpoint(outbox, destination):
    target = Path(destination)
    private_directory(target.parent)
    raw = capture(outbox)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".checkpoint-", delete=False
        ) as output:
            temporary = output.name
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, target, follow_symlinks=False)
        sync_dir(target.parent)
    finally:
        if temporary is not None:
            os.unlink(temporary)
            sync_dir(target.parent)
    return hashlib.sha256(raw).hexdigest()


def restore(checkpoint, expected_digest, destination):
    if not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise ValueError("Require an independently recorded checkpoint digest")
    raw = read_private_bytes(checkpoint, MAX_CHECKPOINT)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_digest):
        raise ValueError("Alert checkpoint digest mismatch")
    value = validate_checkpoint(strict_json_loads(raw))
    target = Path(destination)
    private_directory(target.parent)
    # Only cooperating offline restore tools may publish in this private parent.
    with exclusive_file_lock(target.parent / ".alert-restore.lock", wait_seconds=0):
        if target.exists() or target.is_symlink():
            raise ValueError("Restore destination must be absent")
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".alert-restore-") as work:
            staged = Path(work) / "state"
            staged.mkdir(mode=0o700)
            atomic_write(staged / "outbox.json", value["outbox"])
            for name in COMPANIONS:
                if value[name] is not None:
                    atomic_write(staged / f"outbox.json.{name}.json", value[name])
            if target.exists() or target.is_symlink():
                raise ValueError("Restore destination collision")
            staged.rename(target)
            sync_dir(target.parent)
    # Do not restore stale scheduler or recovery health observations.
    return {
        "status": "restored_isolated",
        "captured_at_epoch": value["captured_at_epoch"],
        "pending_count": len(value["outbox"]["pending"]),
        "receiver_bound": value["receiver"] is not None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("capture")
    save.add_argument("outbox", type=Path)
    save.add_argument("destination", type=Path)
    save.add_argument("--confirm-private-staging", action="store_true", required=True)
    recover = commands.add_parser("restore")
    recover.add_argument("checkpoint", type=Path)
    recover.add_argument("destination", type=Path)
    recover.add_argument("--expected-sha256", required=True)
    recover.add_argument("--confirm-isolated", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            result = {
                "status": "captured_private_staging",
                "sha256": publish_checkpoint(args.outbox, args.destination),
            }
        else:
            result = restore(args.checkpoint, args.expected_sha256, args.destination)
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable", "detail": "Alert checkpoint verification failed"}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
