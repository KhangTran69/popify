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
from contextlib import contextmanager, nullcontext
from pathlib import Path

from scripts.archive_custody import require_same_directory
from scripts.check_operations import (
    atomic_write,
    exclusive_file_lock,
    locked_state,
    private_directory,
    strict_json_loads,
    validate_outbox,
)
from scripts.delivery_evidence import (
    expected_receiver_binding,
    restore_hold_path,
    valid_binding,
    validate_restore_hold,
    validate_selection,
)
from scripts.delivery_evidence import validate as validate_delivery
from scripts.local_evidence import read_private_bytes
from scripts.relay_alerts import retry_matches_event, retry_record

MAX_CHECKPOINT = 1_000_000
COMPANIONS = ("retry", "receiver", "delivery")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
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
    selection = validate_selection(value["receiver"]) if value["receiver"] is not None else None
    retry = retry_record(value["retry"])
    delivery = validate_delivery(value["delivery"]) if value["delivery"] is not None else None
    if retry.get("version") == 3 and retry["receiver_binding"] != selection:
        raise ValueError("Checkpoint retry does not match receiver selection")
    if delivery and delivery["version"] == 2 and delivery["receiver_binding"] != selection:
        raise ValueError("Checkpoint delivery does not match receiver selection")
    pending_ids = [event["event_id"] for event in outbox["pending"]]
    if retry.get("event_id") in pending_ids[1:]:
        raise ValueError("Checkpoint retry refers to a non-head pending event")
    if pending_ids and retry.get("event_id") == pending_ids[0]:
        if not retry_matches_event(retry, outbox["pending"][0]):
            raise ValueError("Checkpoint retry does not match pending event")
        if selection is not None and retry.get("version") != 3:
            raise ValueError("Checkpoint has an unbound in-flight delivery")
    return value


@contextmanager
def locked_checkpoint(outbox):
    """Hold sender publication and outbox locks across a coordinated capture."""
    path = Path(outbox)
    parent = private_directory(path.parent)
    with (
        exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0),
        locked_state(restore_hold_path(path)) as (_, restore_hold),
        locked_state(path) as (_, data),
    ):
        require_same_directory(path.parent, parent)
        hold = validate_restore_hold(restore_hold) if restore_hold is not None else None
        if hold is not None and hold["released_at_epoch"] is None:
            raise ValueError("Checkpoint capture requires release of restored custody hold")
        if data is None:
            raise ValueError("No durable alert state to checkpoint")
        value = {"version": 1, "captured_at_epoch": int(time.time()), "outbox": data}
        for name in COMPANIONS:
            require_same_directory(path.parent, parent)
            with locked_state(path.with_name(path.name + f".{name}.json")) as (_, item):
                value[name] = item
        require_same_directory(path.parent, parent)
        validate_checkpoint(value)
        if hold is not None:
            selection = (
                validate_selection(value["receiver"]) if value["receiver"] is not None else None
            )
            if hold["receiver_binding"] != selection:
                raise ValueError("Checkpoint receiver differs from restored custody hold")
        raw = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode()
        if len(raw) > MAX_CHECKPOINT:
            raise ValueError("Alert checkpoint exceeds size limit")
        yield raw
        require_same_directory(path.parent, parent)


def capture(outbox):
    with locked_checkpoint(outbox) as raw:
        return raw


def publish_checkpoint(outbox, destination):
    target = Path(destination)
    parent = private_directory(target.parent)
    raw = capture(outbox)
    require_same_directory(target.parent, parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".checkpoint-", delete=False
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


def restore(checkpoint, expected_digest, destination, *, pair_digest=None):
    if not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise ValueError("Require an independently recorded checkpoint digest")
    raw = read_private_bytes(checkpoint, MAX_CHECKPOINT)
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_digest):
        raise ValueError("Alert checkpoint digest mismatch")
    value = validate_checkpoint(strict_json_loads(raw))
    if pair_digest is not None and (not valid_binding(pair_digest) or value["receiver"] is None):
        raise ValueError("Paired restore requires a selected receiver and pair digest")
    target = Path(destination)
    parent = private_directory(target.parent)
    # Only cooperating offline restore tools may publish in this private parent.
    with exclusive_file_lock(target.parent / ".alert-restore.lock", wait_seconds=0):
        require_same_directory(target.parent, parent)
        if target.exists() or target.is_symlink():
            raise ValueError("Restore destination must be absent")
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".alert-restore-") as work:
            staged = Path(work) / "state"
            staged.mkdir(mode=0o700)
            atomic_write(staged / "outbox.json", value["outbox"])
            for name in COMPANIONS:
                if value[name] is not None:
                    atomic_write(staged / f"outbox.json.{name}.json", value[name])
            binding = (
                validate_selection(value["receiver"]) if value["receiver"] is not None else None
            )
            hold = {
                "version": 1,
                "checkpoint_sha256": expected_digest,
                "receiver_binding": binding,
                "previous_delivery_epoch": (
                    value["delivery"]["verified_at_epoch"] if value["delivery"] else None
                ),
                "released_at_epoch": None,
            }
            if pair_digest is not None:
                hold.update(version=2, pair_sha256=pair_digest)
            atomic_write(restore_hold_path(staged / "outbox.json"), validate_restore_hold(hold))
            require_same_directory(target.parent, parent)
            if target.exists() or target.is_symlink():
                raise ValueError("Restore destination collision")
            staged.rename(target)
            sync_dir(target.parent)
            require_same_directory(target.parent, parent)
    # Do not restore stale scheduler or recovery health observations.
    return {
        "status": "restored_isolated",
        "captured_at_epoch": value["captured_at_epoch"],
        "pending_count": len(value["outbox"]["pending"]),
        "receiver_bound": value["receiver"] is not None,
        "relay_held": True,
    }


def authorize_resume(
    outbox,
    checkpoint_digest,
    binding,
    *,
    confirm_custody=False,
    now=None,
    pair_digest=None,
    verify_pair=None,
):
    """Release only the selected restore after separately approved custody reconciliation."""
    if not confirm_custody:
        raise ValueError("Receiver custody must be explicitly confirmed")
    path = Path(outbox)
    epoch = int(time.time()) if now is None else now
    with (
        exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0),
        locked_state(restore_hold_path(path)) as (target, previous),
    ):
        hold = validate_restore_hold(previous)
        if (
            not isinstance(checkpoint_digest, str)
            or not hmac.compare_digest(hold["checkpoint_sha256"], checkpoint_digest)
            or hold["receiver_binding"] != binding
        ):
            raise ValueError("Restore checkpoint or receiver selection differs")
        if hold["version"] == 2:
            if (
                not valid_binding(pair_digest)
                or not hmac.compare_digest(hold["pair_sha256"], pair_digest)
                or verify_pair is None
            ):
                raise ValueError("Paired restore requires coordinated custody authorization")
        elif pair_digest is not None or verify_pair is not None:
            raise ValueError("Standalone restore cannot use paired custody authorization")
        with locked_state(path) as (_, outbox_state):
            value = {"version": 1, "captured_at_epoch": epoch, "outbox": outbox_state}
            for name in COMPANIONS:
                with locked_state(path.with_name(path.name + f".{name}.json")) as (_, item):
                    value[name] = item
            validate_checkpoint(value)
            selected = value["receiver"]
            actual = validate_selection(selected) if selected is not None else None
            if actual != binding:
                raise ValueError("Restored receiver selection changed")
            state = retry_record(value["retry"])
            delivery = value["delivery"]
            if binding is None and (
                (delivery is not None and delivery["kind"] != "local")
                or any(
                    event["event_id"] == state.get("event_id") for event in outbox_state["pending"]
                )
            ):
                raise ValueError("Unbound interrupted or HTTPS delivery requires investigation")
            if hold["released_at_epoch"] is None:
                # For a paired restore, hold receiver publication locked while
                # releasing the sender. Standalone authorization is unchanged.
                with verify_pair(value) if verify_pair is not None else nullcontext():
                    hold["released_at_epoch"] = epoch
                    atomic_write(target, validate_restore_hold(hold))
    return {"status": "resume_authorized", "external_acceptance": False}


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
    resume = commands.add_parser("authorize-resume")
    resume.add_argument("outbox", type=Path)
    resume.add_argument("--expected-sha256", required=True)
    custody = resume.add_mutually_exclusive_group(required=True)
    custody.add_argument("--confirm-approved-receiver-custody", action="store_true")
    custody.add_argument("--confirm-local-custody", action="store_true")
    resume.add_argument("--receiver-url-file", type=Path)
    resume.add_argument("--receiver-binding-key-file", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            result = {
                "status": "captured_private_staging",
                "sha256": publish_checkpoint(args.outbox, args.destination),
            }
        elif args.command == "restore":
            result = restore(args.checkpoint, args.expected_sha256, args.destination)
        else:
            binding = None
            if args.confirm_approved_receiver_custody:
                if not args.receiver_url_file or not args.receiver_binding_key_file:
                    raise ValueError("Require separately selected receiver binding inputs")
                binding = expected_receiver_binding(
                    args.receiver_url_file, args.receiver_binding_key_file
                )
            elif args.receiver_url_file or args.receiver_binding_key_file:
                raise ValueError("Local custody cannot select an HTTPS receiver")
            result = authorize_resume(
                args.outbox, args.expected_sha256, binding, confirm_custody=True
            )
    except (OSError, ValueError):
        print(
            json.dumps({"status": "unavailable", "detail": "Alert checkpoint verification failed"})
        )
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
