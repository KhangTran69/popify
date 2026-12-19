"""Coordinated offline checkpoint for a dedicated local reference receiver.

Both sides are captured under the sender relay/outbox and receiver publication
locks. The plaintext pair is private staging for approved encrypted custody.
No network access or scheduler restart is performed. Release requires a
separate explicit custody confirmation and verification of both restored sides.
"""

import argparse
import hashlib
import hmac
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from scripts import alert_checkpoint, receiver_checkpoint
from scripts.archive_custody import private_dir, require_same_directory, strict_json, sync_dir
from scripts.check_operations import exclusive_file_lock
from scripts.delivery_evidence import expected_receiver_binding, valid_binding, validate_selection
from scripts.local_evidence import read_private_bytes
from scripts.relay_alerts import BlockedDeliveryError, remote_event_bytes, retry_record

MAX_PAIR = 6_000_000


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode()


def validate_pair(value, binding):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "sender", "receiver"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not valid_binding(binding)
    ):
        raise ValueError("Invalid coordinated checkpoint")
    sender = alert_checkpoint.validate_checkpoint(value["sender"])
    receiver = receiver_checkpoint.validate_snapshot(value["receiver"], binding)
    if sender["receiver"] is None or validate_selection(sender["receiver"]) != binding:
        raise ValueError("Sender does not select the reference receiver")
    if receiver["captured_at_epoch"] < sender["captured_at_epoch"]:
        raise ValueError("Coordinated checkpoint clock rollback")
    pending = sender["outbox"]["pending"]
    receipts = {item["event_id"]: item for item in receiver["receipts"]}
    retry = retry_record(sender["retry"])
    for index, event in enumerate(pending):
        receipt = receipts.get(event["event_id"])
        if receipt is None:
            continue
        try:
            same = remote_event_bytes(event) == remote_event_bytes(receipt)
        except BlockedDeliveryError as exc:
            raise ValueError("Invalid pending receipt metadata") from exc
        if not same or index != 0 or retry.get("event_id") != event["event_id"]:
            raise ValueError("Conflicting or out-of-order coordinated receipt")
    # A crash after durable sender acknowledgement but before retry cleanup
    # leaves a bound retry for an event that is no longer pending.
    if retry.get("version") == 3 and retry["event_id"] not in {
        event["event_id"] for event in pending
    }:
        if retry["event_id"] not in receipts:
            raise ValueError("Acknowledged retry is missing its receiver receipt")
        # A bound relay records delivery before removing the durable head,
        # and only then clears its in-flight retry. Other retry states do not
        # demonstrate an interrupted acknowledgement cleanup.
        delivery = sender["delivery"]
        if retry["reason"] != "in_flight" or delivery is None or delivery["version"] != 2:
            raise ValueError("Acknowledged retry lacks matching delivery state")
    if sender["delivery"] is not None and not receipts:
        raise ValueError("Delivery history has no surviving receiver receipts")
    return value


def capture(outbox, receipt_dir, binding):
    outbox, receipt_dir = Path(outbox), Path(receipt_dir)
    if outbox.parent.resolve() == receipt_dir.resolve():
        raise ValueError("Sender and receiver storage must be distinct")
    with alert_checkpoint.locked_checkpoint(outbox) as sender:
        receiver = receiver_checkpoint.capture(receipt_dir, binding)
        value = {"version": 1, "sender": strict_json(sender), "receiver": strict_json(receiver)}
        raw = encode(validate_pair(value, binding))
        if len(raw) > MAX_PAIR:
            raise ValueError("Coordinated checkpoint exceeds size bound")
        return raw


def publish(outbox, receipt_dir, destination, binding):
    target = Path(destination)
    parent = private_dir(target.parent)
    if any(
        target.parent.resolve().is_relative_to(source.resolve())
        for source in (Path(outbox).parent, Path(receipt_dir))
    ):
        raise ValueError("Use private staging outside live sender and receiver storage")
    raw = capture(outbox, receipt_dir, binding)
    require_same_directory(target.parent, parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".paired-checkpoint-", delete=False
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
    return digest(raw)


def write_private(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as output:
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())


def read_pair(snapshot, expected_digest, binding):
    if not valid_binding(expected_digest):
        raise ValueError("Require an independently recorded paired checkpoint digest")
    raw = read_private_bytes(snapshot, MAX_PAIR)
    if not hmac.compare_digest(digest(raw), expected_digest):
        raise ValueError("Coordinated checkpoint digest mismatch")
    value = validate_pair(strict_json(raw), binding)
    if encode(value) != raw:
        raise ValueError("Coordinated checkpoint is not canonical")
    return value


def restore(snapshot, expected_digest, binding, destination):
    value = read_pair(snapshot, expected_digest, binding)
    sender_raw = encode(value["sender"])
    receiver_raw = receiver_checkpoint.canonical(value["receiver"])
    if len(sender_raw) > alert_checkpoint.MAX_CHECKPOINT or (
        len(receiver_raw) > receiver_checkpoint.MAX_SNAPSHOT_BYTES
    ):
        raise ValueError("Component checkpoint exceeds size bound")
    sender_digest, receiver_digest = digest(sender_raw), digest(receiver_raw)
    target = Path(destination)
    parent = private_dir(target.parent)
    with exclusive_file_lock(target.parent / ".paired-restore.lock", wait_seconds=0):
        require_same_directory(target.parent, parent)
        if target.exists() or target.is_symlink():
            raise ValueError("Paired restore destination must be absent")
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".paired-restore-") as work:
            work = Path(work)
            stage = work / "pair"
            stage.mkdir(mode=0o700)
            sender_input, receiver_input = work / "sender.json", work / "receiver.json"
            write_private(sender_input, sender_raw)
            write_private(receiver_input, receiver_raw)
            alert_checkpoint.restore(
                sender_input, sender_digest, stage / "sender", pair_digest=expected_digest
            )
            receiver_checkpoint.restore(
                receiver_input, receiver_digest, binding, stage / "receiver"
            )
            sync_dir(stage)
            require_same_directory(target.parent, parent)
            if target.exists() or target.is_symlink():
                raise ValueError("Paired restore destination collision")
            stage.rename(target)
            sync_dir(target.parent)
            require_same_directory(target.parent, parent)
    return {
        "status": "restored_isolated",
        "sender_sha256": sender_digest,
        "receiver_sha256": receiver_digest,
        "relay_held": True,
        "external_acceptance": False,
    }


def authorize_resume(
    snapshot, expected_digest, binding, destination, *, confirm_custody=False, now=None
):
    """Reverify both isolated components before releasing the paired handoff hold."""
    if not confirm_custody:
        raise ValueError("Paired receiver custody must be explicitly confirmed")
    value = read_pair(snapshot, expected_digest, binding)
    root = Path(destination)
    root_identity = private_dir(root)
    sender = root / "sender"
    receiver = root / "receiver"
    sender_identity = private_dir(sender)
    receiver_identity = private_dir(receiver)

    @contextmanager
    def verify_pair(current):
        require_same_directory(root, root_identity)
        require_same_directory(sender, sender_identity)
        require_same_directory(receiver, receiver_identity)
        expected_sender = value["sender"]
        if {
            **current,
            "captured_at_epoch": expected_sender["captured_at_epoch"],
        } != expected_sender:
            raise ValueError("Restored sender state differs from the selected pair")
        with receiver_checkpoint.locked_capture(receiver, binding) as observed:
            actual = strict_json(observed)
            expected_receiver = value["receiver"]
            actual["captured_at_epoch"] = expected_receiver["captured_at_epoch"]
            if actual != expected_receiver:
                raise ValueError("Restored receiver inventory differs from the selected pair")
            require_same_directory(root, root_identity)
            require_same_directory(sender, sender_identity)
            require_same_directory(receiver, receiver_identity)
            yield

    return alert_checkpoint.authorize_resume(
        sender / "outbox.json",
        digest(encode(value["sender"])),
        binding,
        confirm_custody=True,
        now=now,
        pair_digest=expected_digest,
        verify_pair=verify_pair,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receiver-url-file", required=True, type=Path)
    parser.add_argument("--receiver-binding-key-file", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("capture")
    save.add_argument("outbox", type=Path)
    save.add_argument("receipt_dir", type=Path)
    save.add_argument("destination", type=Path)
    save.add_argument("--confirm-private-staging", action="store_true", required=True)
    recover = commands.add_parser("restore")
    recover.add_argument("snapshot", type=Path)
    recover.add_argument("destination", type=Path)
    recover.add_argument("--expected-sha256", required=True)
    recover.add_argument("--confirm-isolated", action="store_true", required=True)
    resume = commands.add_parser("authorize-resume")
    resume.add_argument("snapshot", type=Path)
    resume.add_argument("destination", type=Path)
    resume.add_argument("--expected-sha256", required=True)
    resume.add_argument("--confirm-approved-paired-custody", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        binding = expected_receiver_binding(args.receiver_url_file, args.receiver_binding_key_file)
        if args.command == "capture":
            result = {
                "status": "captured_private_staging",
                "sha256": publish(args.outbox, args.receipt_dir, args.destination, binding),
            }
        elif args.command == "restore":
            result = restore(args.snapshot, args.expected_sha256, binding, args.destination)
        else:
            result = authorize_resume(
                args.snapshot,
                args.expected_sha256,
                binding,
                args.destination,
                confirm_custody=args.confirm_approved_paired_custody,
            )
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable", "detail": "Paired checkpoint rejected"}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
