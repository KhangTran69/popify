"""Read-only operational check for a trusted scheduler; exits 0/1/2.

Optional local state tracks alert transitions without sending external messages.
Use a trusted private directory and one state file per monitored environment.
"""

import argparse
import fcntl
import json
import os
import re
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal, configure_monitor_transaction
from app.operations import operational_snapshot
from scripts.archive_custody import fingerprint, validate_json_depth
from scripts.audit_health import read_status as read_audit_health
from scripts.local_evidence import read_bounded
from scripts.recovery_health import read_status
from scripts.recovery_objectives import RPO_LIMIT_SECONDS
from scripts.recovery_retention import read_health as read_retention_health
from scripts.runtime_role import verify_current_runtime_role
from scripts.stack_health import read_status as read_stack_health
from scripts.wal_health import WAL_STATUS_SQL, archive_conditions


def strict_json_loads(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError("Non-finite JSON constant")

    try:
        return validate_json_depth(
            json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        )
    except RecursionError:
        raise ValueError("Operational metadata nesting exceeds parser limit") from None


def valid_code(code):
    return isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,99}", code) is not None


def valid_alert_fields(alert):
    return (
        valid_code(alert.get("code"))
        and alert.get("severity") in ("warning", "critical")
        and all(
            isinstance(alert.get(key), str) and 1 <= len(alert[key]) <= 2048
            for key in ("message", "action")
        )
    )


RECOVERY_CODES = (
    "recovery_health_stale",
    "recovery_chain_failed",
    "recovery_redundancy_failed",
    "recovery_rehearsal_failed",
    "recovery_key_unusable",
    "recovery_key_check_unavailable",
)
AUDIT_CODES = ("audit_health_stale", "audit_integrity_failed")
WAL_CODES = ("wal_archive_unavailable", "wal_archive_failed", "wal_archive_stale")
RETENTION_CODES = (
    "retention_health_stale",
    "retention_inventory_failed",
    "retention_redundancy_failed",
    "retention_key_referenced",
)
STACK_CODES = (
    "stack_health_stale",
    "stack_chain_failed",
    "stack_redundancy_failed",
    "stack_rehearsal_failed",
    "stack_key_unusable",
    "stack_key_check_unavailable",
    "stack_point_witness_unavailable",
    "stack_point_stale",
)


def preserve_alerts(snapshot, codes):
    snapshot["preserve_codes"] = sorted(set(snapshot.get("preserve_codes", [])) | set(codes))


def validate_snapshot(snapshot):
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("status") not in ("attention", "healthy", "unavailable")
        or not isinstance(snapshot.get("alerts"), list)
        or len(snapshot["alerts"]) > 100
    ):
        raise ValueError("Invalid operational snapshot")
    preserve = snapshot.get("preserve_codes", [])
    if (
        not isinstance(preserve, list)
        or len(preserve) > 100
        or any(not valid_code(code) for code in preserve)
    ):
        raise ValueError("Invalid unobserved alert codes")
    codes = set()
    for alert in snapshot["alerts"]:
        if (
            not isinstance(alert, dict)
            or set(alert) != {"code", "severity", "message", "action"}
            or not valid_alert_fields(alert)
            or alert["code"] in codes
        ):
            raise ValueError("Invalid operational alert")
        codes.add(alert["code"])


def alert_transitions(previous, snapshot, now, repeat_seconds):
    """Return a bounded state and open/reminder/resolved events.

    An unavailable snapshot cannot prove prior business alerts are resolved.
    """
    validate_snapshot(snapshot)
    current = {alert["code"]: alert for alert in snapshot["alerts"]}
    state = {}
    events = []
    for code, alert in current.items():
        last = previous.get(code)
        if last is None or now - last >= repeat_seconds or now < last:
            events.append({**alert, "transition": "opened" if last is None else "reminder"})
            state[code] = now
        else:
            state[code] = last
    for code, last in previous.items():
        if code in current:
            continue
        if snapshot["status"] == "unavailable" or code in snapshot.get("preserve_codes", []):
            state[code] = last
        else:
            events.append({"code": code, "transition": "resolved"})
    return state, events


def mark_unconfirmed(snapshot, state):
    # Missing evidence or a disabled optional probe is not proof of recovery.
    current = {item["code"] for item in snapshot["alerts"]}
    unconfirmed = sorted(set(state) - current)
    if unconfirmed:
        snapshot["unconfirmed_alert_codes"] = unconfirmed
        if snapshot["status"] == "healthy":
            snapshot["status"] = "attention"


MAX_PENDING_EVENTS = 500


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Use an existing owner-only state directory")
    return info


def private_regular(fd, *, single_link=False):
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (single_link and info.st_nlink != 1)
    ):
        raise ValueError("Use an owner-only regular state file")
    return info


def read_private_bytes(fd, maximum, *, single_link=True):
    """Read a bounded stable private file without following another descriptor."""
    before = private_regular(fd, single_link=single_link)
    if not 1 <= before.st_size <= maximum:
        raise ValueError("Invalid private state file size")
    with os.fdopen(fd, "rb", closefd=False) as source:
        raw = source.read(maximum + 1)
    after = private_regular(fd, single_link=single_link)
    if len(raw) != before.st_size or len(raw) > maximum:
        raise ValueError("Private state file changed while reading")
    if fingerprint(before) != fingerprint(after):
        raise ValueError("Private state file changed while reading")
    return raw


STATE_LOCK_WAIT_SECONDS = 2


class MonitorLockBusy(ValueError):
    """A valid state lock is held by another operation."""


@contextmanager
def exclusive_file_lock(lock_path, *, wait_seconds, create=True):
    parent = private_directory(lock_path.parent)
    # Nonblocking open prevents a planted FIFO from hanging the scheduler.
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    lock_fd = os.open(lock_path, flags, 0o600)
    try:
        # Inspect the descriptor before creating a seekable text stream.
        private_regular(lock_fd, single_link=True)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MonitorLockBusy("Monitor lock is busy") from None
                time.sleep(min(0.05, remaining))
        current = private_regular(lock_fd, single_link=True)
        named = lock_path.lstat()
        named_parent = private_directory(lock_path.parent)
        if (current.st_dev, current.st_ino) != (named.st_dev, named.st_ino) or (
            parent.st_dev,
            parent.st_ino,
        ) != (named_parent.st_dev, named_parent.st_ino):
            raise ValueError("Monitor lock or directory changed while acquiring")
        yield
    finally:
        os.close(lock_fd)


@contextmanager
def locked_state(path):
    path = Path(path)
    with exclusive_file_lock(
        path.with_name(path.name + ".lock"), wait_seconds=STATE_LOCK_WAIT_SECONDS
    ):
        try:
            path.lstat()
        except FileNotFoundError:
            previous = None
        else:
            # Missing after the initial lookup is corruption/substitution,
            # not permission to initialize an empty outbox or retry record.
            previous = read_bounded(path, 512_000, strict_json_loads, private=True)
            if previous is None:
                raise ValueError("Invalid monitor state file")
        yield path, previous


def atomic_write(path, value):
    # Never publish a file that the next bounded reader would reject.
    encoded = json.dumps(value, sort_keys=True, allow_nan=False)
    if len(encoded.encode("utf-8")) > 512_000:
        raise ValueError("Alert state exceeds durable storage bound")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=".monitor-", delete=False
        ) as output:
            temp = output.name
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)


def validate_state(previous):
    if (
        not isinstance(previous, dict)
        or len(previous) > 100
        or any(
            not valid_code(key) or type(value) is not int or not 0 <= value <= 2**53 - 1
            for key, value in previous.items()
        )
    ):
        raise ValueError("Invalid monitor state")


def update_state(path, snapshot, repeat_seconds):
    with locked_state(path) as (state_path, previous):
        previous = {} if previous is None else previous
        validate_state(previous)
        state, events = alert_transitions(previous, snapshot, int(time.time()), repeat_seconds)
        mark_unconfirmed(snapshot, state)
        validate_state(state)
        atomic_write(state_path, state)
        return events


def validate_outbox(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "state", "pending"}
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise ValueError("Invalid alert outbox version")
    validate_state(data["state"])
    pending = data["pending"]
    if not isinstance(pending, list) or len(pending) > MAX_PENDING_EVENTS:
        raise ValueError("Invalid alert outbox")
    ids = set()
    for event in pending:
        if not isinstance(event, dict):
            raise ValueError("Invalid alert event")  # noqa: TRY004 - uniform state-corruption error contract
        event_id = event.get("event_id")
        if (
            not isinstance(event_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", event_id)
            or event_id in ids
        ):
            raise ValueError("Invalid alert event ID")
        required = {"event_id", "code", "transition", "observed_at_epoch"}
        if event.get("transition") in ("opened", "reminder"):
            required |= {"severity", "message", "action"}
            if not valid_alert_fields(event):
                raise ValueError("Invalid operational alert")
        elif event.get("transition") != "resolved":
            raise ValueError("Invalid alert transition")
        if set(event) != required or not valid_code(event.get("code")):
            raise ValueError("Invalid alert event fields")
        observed = event.get("observed_at_epoch")
        if type(observed) is not int or not 0 <= observed <= 2**53 - 1:
            raise ValueError("Invalid alert event timestamp")
        ids.add(event_id)


def update_outbox(
    path,
    snapshot=None,
    repeat_seconds=900,
    *,
    acknowledge=None,
    expected_event=None,
    allowed_codes=None,
):
    """Atomically persist alert transitions before exposing them to a relay.

    Pending events survive a failed relay or process restart; acknowledgement
    is explicit and idempotent. The caller must deduplicate by event_id.
    Automated relays additionally compare the accepted immutable event under
    the state lock before removing it; manual receipt acknowledgements retain
    their existing explicit ID contract.
    """
    if expected_event is not None and (
        acknowledge is None or expected_event.get("event_id") != acknowledge
    ):
        raise ValueError("Expected receipt does not match acknowledgement")
    with locked_state(path) as (state_path, previous):
        if expected_event is not None and previous is None:
            raise ValueError("Alert outbox disappeared before acknowledgement")
        data = {"version": 1, "state": {}, "pending": []} if previous is None else previous
        validate_outbox(data)
        state, pending = data["state"], data["pending"]
        if allowed_codes is not None:
            existing_codes = set(state) | {event["code"] for event in pending}
            incoming_codes = {item["code"] for item in snapshot["alerts"]} if snapshot else set()
            if not (existing_codes | incoming_codes) <= set(allowed_codes):
                raise ValueError("Outbox contains unrelated alert codes")
        if acknowledge is not None:
            if expected_event is not None:
                matches = [event for event in pending if event["event_id"] == acknowledge]
                if matches and (matches[0] != expected_event or pending[0] != expected_event):
                    raise ValueError("Pending alert changed before acknowledgement")
            pending = [event for event in pending if event["event_id"] != acknowledge]
        elif snapshot is not None:
            now = int(time.time())
            state, events = alert_transitions(state, snapshot, now, repeat_seconds)
            mark_unconfirmed(snapshot, state)
            # Do not create another reminder when an open/reminder for this
            # incident is still pending. Existing events are never removed;
            # a new opening or resolution is always retained.
            last_pending = {event["code"]: event["transition"] for event in pending}
            events = [
                event
                for event in events
                if event["transition"] != "reminder"
                or last_pending.get(event["code"]) not in ("opened", "reminder")
            ]
            # Never silently drop alerts; an operator must resolve a saturated relay.
            if len(pending) + len(events) > MAX_PENDING_EVENTS:
                raise ValueError("Alert outbox is full")
            pending = pending + [
                {**event, "event_id": uuid.uuid4().hex, "observed_at_epoch": now}
                for event in events
            ]
        # A relay can drain a saturated outbox without collecting a snapshot
        # or rewriting the durable state. Existing IDs and ordering are preserved.
        if acknowledge is not None or snapshot is not None:
            next_state = {"version": 1, "state": state, "pending": pending}
            validate_outbox(next_state)
            atomic_write(state_path, next_state)
        return pending


def manual_acknowledge(path, event_id):
    """Retain legacy manual delivery only for an unbound outbox.

    A selected receiver or its durable retry must be resolved through the
    matching relay. Take the same lock as the relay so selection cannot race
    the ID-only acknowledgement.
    """
    from scripts.delivery_evidence import enforce_selection, require_restored_handoff_released
    from scripts.relay_alerts import require_retry_receiver, retry_record

    path = Path(path)
    with exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0):
        if require_restored_handoff_released(path, None) is not None:
            raise ValueError("Restored handoff cannot use ID-only acknowledgement")
        enforce_selection(path, None)
        pending = update_outbox(path)
        with locked_state(path.with_name(path.name + ".retry.json")) as (_, previous):
            retry = retry_record(previous)
        for event in pending:
            if event["event_id"] == event_id:
                require_retry_receiver(retry, event, None)
        return update_outbox(path, acknowledge=event_id)


def handoff_summary(pending, now, max_unacknowledged_seconds):
    age = max(0, now - min(e["observed_at_epoch"] for e in pending)) if pending else None
    return {
        "pending_count": len(pending),
        "oldest_pending_seconds": age,
        "status": "clear"
        if age is None
        else "overdue"
        if age >= max_unacknowledged_seconds
        else "awaiting_acknowledgement",
        "max_unacknowledged_seconds": max_unacknowledged_seconds,
    }


def record_heartbeat(outbox, component, status, *, now=None):
    """Publish bounded scheduler completion evidence, independently of alert state."""
    if component not in ("monitor", "relay") or status not in (0, 1, 2):
        raise ValueError("Invalid heartbeat component or status")
    now = int(time.time()) if now is None else now
    path = Path(outbox).with_name(Path(outbox).name + "." + component + ".heartbeat.json")
    receipt = {"version": 1, "component": component, "completed_at_epoch": now, "exit_code": status}
    validate_heartbeat(receipt, component)
    with locked_state(path) as (target, previous):
        if previous is not None:
            validate_heartbeat(previous, component)
            if now < previous["completed_at_epoch"]:
                raise ValueError("Heartbeat clock rollback")
        atomic_write(target, receipt)


def validate_heartbeat(data, component):
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "component", "completed_at_epoch", "exit_code"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["component"] != component
        or type(data["completed_at_epoch"]) is not int
        or not 0 <= data["completed_at_epoch"] <= 2**53 - 1
        or type(data["exit_code"]) is not int
        or data["exit_code"] not in (0, 1, 2)
    ):
        raise ValueError("Invalid scheduler heartbeat")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--state-file", help="private local JSON state file for transition deduplication"
    )
    mode.add_argument(
        "--outbox-file", help="private durable alert outbox with explicit delivery acknowledgement"
    )
    relay = parser.add_mutually_exclusive_group()
    relay.add_argument(
        "--ack-event", help="acknowledge a delivered event ID; requires --outbox-file"
    )
    relay.add_argument(
        "--list-pending",
        action="store_true",
        help="read pending events without polling the database; requires --outbox-file",
    )
    parser.add_argument("--recovery-health-file", help="private aggregate recovery-check receipt")
    parser.add_argument("--retention-health-file", help="private aggregate retention-check receipt")
    parser.add_argument(
        "--stack-health-file", help="private aggregate full-stack recovery health receipt"
    )
    parser.add_argument("--recovery-generation-binding-file")
    parser.add_argument("--stack-generation-binding-file")
    parser.add_argument("--max-recovery-health-age-seconds", type=int, default=3600)
    parser.add_argument("--require-runtime-grants", action="store_true")
    parser.add_argument("--require-anchored-audit-checkpoint", action="store_true")
    parser.add_argument("--require-recovery-key-check", action="store_true")
    parser.add_argument("--require-measured-recovery-rehearsal", action="store_true")
    parser.add_argument("--require-stack-key-check", action="store_true")
    parser.add_argument("--require-stack-point-witness", action="store_true")
    parser.add_argument("--require-measured-stack-rehearsal", action="store_true")
    parser.add_argument("--audit-health-file", help="private aggregate audit comparison receipt")
    parser.add_argument("--max-audit-health-age-seconds", type=int, default=3600)
    parser.add_argument(
        "--require-wal-archive", action="store_true", help="require active PostgreSQL archive mode"
    )
    parser.add_argument("--max-wal-archive-age-seconds", type=int, default=900)
    parser.add_argument("--repeat-seconds", type=int, default=900)
    parser.add_argument(
        "--record-heartbeat", action="store_true", help="record completed scheduled outbox polls"
    )
    parser.add_argument(
        "--max-unacknowledged-seconds",
        type=int,
        default=900,
        help="escalate a stalled alert handoff independently of business health",
    )
    args = parser.parse_args(argv)
    if (
        not 60 <= args.max_recovery_health_age_seconds <= 86400
        or not 60 <= args.max_wal_archive_age_seconds <= 86400
        or not 60 <= args.max_audit_health_age_seconds <= 86400
    ):
        parser.error("Recovery and WAL thresholds must be between 60 and 86400 seconds")
    if (
        args.require_recovery_key_check
        or args.require_measured_recovery_rehearsal
        or args.recovery_generation_binding_file
    ) and not args.recovery_health_file:
        parser.error("Required recovery checks need --recovery-health-file")
    if (
        args.require_stack_key_check
        or args.require_stack_point_witness
        or args.require_measured_stack_rehearsal
        or args.stack_generation_binding_file
    ) and not args.stack_health_file:
        parser.error("Required stack checks need --stack-health-file")
    if args.require_anchored_audit_checkpoint and not args.audit_health_file:
        parser.error("Required audit baseline binding needs --audit-health-file")
    if not 60 <= args.repeat_seconds <= 86400:
        parser.error("repeat-seconds must be between 60 and 86400")
    if not 60 <= args.max_unacknowledged_seconds <= 86400:
        parser.error("max-unacknowledged-seconds must be between 60 and 86400")
    if args.record_heartbeat and (not args.outbox_file or args.list_pending or args.ack_event):
        parser.error("Heartbeat recording requires a scheduled outbox poll.")
    if args.list_pending:
        if not args.outbox_file:
            parser.error("--list-pending requires --outbox-file")
        try:
            pending = update_outbox(args.outbox_file)
        except (OSError, ValueError):
            print(
                json.dumps({"status": "unavailable", "state_error": "Unable to read alert outbox."})
            )
            return 2
        print(
            json.dumps(
                {
                    "status": "pending" if pending else "clear",
                    "pending_count": len(pending),
                    "pending_events": pending,
                    "handoff": handoff_summary(
                        pending, int(time.time()), args.max_unacknowledged_seconds
                    ),
                }
            )
        )
        return 1 if pending else 0
    if args.ack_event:
        if (
            not args.outbox_file
            or len(args.ack_event) != 32
            or any(c not in "0123456789abcdef" for c in args.ack_event)
        ):
            parser.error("--ack-event requires --outbox-file and a valid event ID")
        try:
            pending = manual_acknowledge(args.outbox_file, args.ack_event)
        except (OSError, ValueError):
            print(
                json.dumps(
                    {"status": "unavailable", "state_error": "Unable to acknowledge alert event."}
                )
            )
            return 2
        print(json.dumps({"status": "acknowledged", "pending_count": len(pending)}))
        return 0
    state_file = args.state_file or args.outbox_file
    if not state_file:
        return collect_and_publish(args)
    # Serialize producers before collecting a snapshot, so a slow older poll
    # cannot publish after a newer one. Relays use only the short state lock.
    path = Path(state_file)
    try:
        with exclusive_file_lock(path.with_name(path.name + ".poll.lock"), wait_seconds=0):
            result = collect_and_publish(args)
            if args.record_heartbeat:
                record_heartbeat(args.outbox_file, "monitor", result)
            return result
    except (OSError, ValueError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "state_error": "Monitor poll lock unavailable; retry on the next scheduled check.",
                }
            )
        )
        return 2


def add_operational_alert(snapshot, code, severity, message, action):
    snapshot["alerts"].append(
        {"code": code, "severity": severity, "message": message, "action": action}
    )
    if snapshot["status"] == "healthy":
        snapshot["status"] = "attention"


def check_wal_archiver(db, snapshot, maximum_age):
    if db.get_bind().dialect.name != "postgresql":
        preserve_alerts(snapshot, WAL_CODES[1:])
        add_operational_alert(
            snapshot,
            "wal_archive_unavailable",
            "critical",
            "Required PostgreSQL archive status unavailable.",
            "Inspect approved database and archive configuration.",
        )
        return
    row = db.execute(text(WAL_STATUS_SQL)).one()
    codes = archive_conditions(*row, maximum_age)
    if "wal_archive_unavailable" in codes:
        preserve_alerts(snapshot, WAL_CODES[1:])
        add_operational_alert(
            snapshot,
            "wal_archive_unavailable",
            "critical",
            "Required WAL archiving is disabled.",
            "Inspect approved archive configuration; do not delete retained WAL.",
        )
    if "wal_archive_failed" in codes:
        add_operational_alert(
            snapshot,
            "wal_archive_failed",
            "critical",
            "PostgreSQL reports an archive failure newer than its last success.",
            "Check private storage, keyring, archive retries and disk pressure.",
        )
    if "wal_archive_stale" in codes:
        add_operational_alert(
            snapshot,
            "wal_archive_stale",
            "warning",
            "No recent successful WAL archive is recorded.",
            "Check archive lag and workload activity; verify custody before pruning.",
        )


def add_recovery_health(
    snapshot,
    path,
    maximum_age,
    now,
    *,
    require_key=False,
    require_measured_rehearsal=False,
    expected_binding_file=None,
):
    result = read_status(path, now, maximum_age, expected_binding_file=expected_binding_file)
    if result is None:
        preserve_alerts(snapshot, RECOVERY_CODES[1:])
        add_operational_alert(
            snapshot,
            "recovery_health_stale",
            "critical",
            "Recovery check receipt missing, invalid or stale.",
            "Run the approved independent recovery check; preserve backup copies.",
        )
        return
    if result["integrity"] != "verified":
        add_operational_alert(
            snapshot,
            "recovery_chain_failed",
            "critical",
            "Recovery set integrity or completeness check failed.",
            "Preserve all archives; inspect the private catalog and missing or corrupt segments.",
        )
    if result["redundancy"] != "verified":
        add_operational_alert(
            snapshot,
            "recovery_redundancy_failed",
            "critical",
            "Independent recovery copy not verified.",
            "Suspend retention and key retirement; verify a separate recovery set.",
        )
    if result["rehearsal"] != "passed" or (
        require_measured_rehearsal
        and (
            result.get("rehearsal_scope") != "operator_supplied"
            or result.get("rehearsal_valid_until_epoch") is None
        )
    ):
        add_operational_alert(
            snapshot,
            "recovery_rehearsal_failed",
            "critical",
            "Matching recovery rehearsal evidence failed or is unavailable.",
            "Run an approved isolated recovery drill and record its actual result.",
        )
    add_key_usability(snapshot, result)
    add_required_key_check(snapshot, result, "recovery", require_key)


def add_key_usability(snapshot, result):
    if result.get("key_usability") == "failed":
        add_operational_alert(
            snapshot,
            "recovery_key_unusable",
            "critical",
            "Independent recovery-key decryption check failed.",
            "Preserve all ciphertext and keys; inspect independent recovery custody.",
        )
    elif result.get("key_usability") != "verified":
        preserve_alerts(snapshot, ("recovery_key_unusable",))


def add_required_key_check(snapshot, result, prefix, required):
    code = f"{prefix}_key_check_unavailable"
    if not required:
        preserve_alerts(snapshot, (code,))
    elif result.get("key_usability") not in ("verified", "failed"):
        add_operational_alert(
            snapshot,
            code,
            "critical",
            "Required independent key verification is unavailable.",
            "Run the approved key check on the isolated custodian.",
        )


def add_required_stack_point(snapshot, result, now, required, *, allow_synthetic=False):
    codes = ("stack_point_witness_unavailable", "stack_point_stale")
    if not required:
        preserve_alerts(snapshot, codes)
        return
    allowed = ("operator_supplied", "synthetic") if allow_synthetic else ("operator_supplied",)
    if result.get("point_scope") not in allowed or result.get("point_age_seconds") is None:
        preserve_alerts(snapshot, codes[1:])
        add_operational_alert(
            snapshot,
            codes[0],
            "critical",
            "Required catalog-bound PostgreSQL recovery point witness is unavailable.",
            "Verify the recorded recovery point and independent custody.",
        )
        return
    age = result["point_age_seconds"] + now - result["checked_at_epoch"]
    if age > RPO_LIMIT_SECONDS:
        add_operational_alert(
            snapshot,
            codes[1],
            "critical",
            "Verified PostgreSQL recovery point is older than the 24-hour objective.",
            "Verify a newer complete recovery generation; preserve existing copies.",
        )


def add_stack_health(
    snapshot,
    path,
    maximum_age,
    now,
    *,
    require_key=False,
    require_point=False,
    allow_synthetic=False,
    require_measured_rehearsal=False,
    expected_binding_file=None,
):
    result = read_stack_health(path, now, maximum_age, expected_binding_file=expected_binding_file)
    if result is None:
        preserve_alerts(snapshot, STACK_CODES[1:])
        add_operational_alert(
            snapshot,
            "stack_health_stale",
            "critical",
            "Full-stack recovery health receipt unavailable or stale.",
            "Verify the complete offsite PostgreSQL, n8n and configuration set.",
        )
        return
    if result["integrity"] != "verified":
        add_operational_alert(
            snapshot,
            "stack_chain_failed",
            "critical",
            "Full-stack recovery ciphertext or catalog cannot be verified.",
            "Preserve all copies; inspect the isolated recovery catalog.",
        )
    if result["redundancy"] != "verified":
        add_operational_alert(
            snapshot,
            "stack_redundancy_failed",
            "critical",
            "Independent full-stack survivor is not verified.",
            "Suspend retention and key retirement; verify an intact separate copy.",
        )
    measured_scopes = (
        ("operator_supplied", "synthetic") if allow_synthetic else ("operator_supplied",)
    )
    if result["rehearsal"] != "passed" or (
        require_measured_rehearsal
        and (
            result.get("rehearsal_scope") not in measured_scopes
            or result.get("rehearsal_valid_until_epoch") is None
        )
    ):
        add_operational_alert(
            snapshot,
            "stack_rehearsal_failed",
            "critical",
            "Matching full-stack restore evidence is failed or unavailable.",
            "Rehearse the exact recovery generation on a disposable host.",
        )
    if result["key_usability"] == "failed":
        add_operational_alert(
            snapshot,
            "stack_key_unusable",
            "critical",
            "Full-stack replacement key cannot decrypt required components.",
            "Preserve original and replacement keys; check isolated custodian.",
        )
    elif result["key_usability"] != "verified":
        preserve_alerts(snapshot, ("stack_key_unusable",))
    add_required_key_check(snapshot, result, "stack", require_key)
    add_required_stack_point(snapshot, result, now, require_point, allow_synthetic=allow_synthetic)


def add_retention_health(snapshot, path, maximum_age, now):
    result = read_retention_health(path, now, maximum_age)
    if result is None:
        preserve_alerts(snapshot, RETENTION_CODES[1:])
        add_operational_alert(
            snapshot,
            "retention_health_stale",
            "critical",
            "Retention review receipt missing, stale or invalid.",
            "Suspend retention and key retirement until a fresh review is verified.",
        )
        return
    if result["inventory"] != "verified":
        preserve_alerts(snapshot, RETENTION_CODES[2:])
        add_operational_alert(
            snapshot,
            "retention_inventory_failed",
            "critical",
            "Registered recovery dependencies could not be verified.",
            "Preserve all sets and keys; inspect the private inventory and custody locks.",
        )
        return
    if result["redundancy"] != "verified":
        add_operational_alert(
            snapshot,
            "retention_redundancy_failed",
            "critical",
            "Registered recovery sets lack verified independent redundancy.",
            "Suspend retention; establish a verified independent surviving copy.",
        )
    if result["key_review"] == "referenced":
        add_operational_alert(
            snapshot,
            "retention_key_referenced",
            "critical",
            "A proposed retirement key is still required by a registered recovery set.",
            "Do not retire the key; retain dependent sets and obtain independent recovery evidence.",
        )
    elif result["key_review"] in ("not_requested", "unknown"):
        preserve_alerts(snapshot, ("retention_key_referenced",))


def add_audit_health(snapshot, path, maximum_age, now, *, require_anchor=False):
    receipt = read_audit_health(path, now, maximum_age)
    if (
        receipt is None
        or receipt["status"] == "unavailable"
        or (
            require_anchor
            and receipt["status"] == "verified"
            and receipt.get("baseline_binding") != "matched"
        )
    ):
        preserve_alerts(snapshot, AUDIT_CODES[1:])
        add_operational_alert(
            snapshot,
            "audit_health_stale",
            "critical",
            "Independent audit comparison is unavailable or stale.",
            "Check the approved custodian schedule and preserve existing checkpoints.",
        )
    elif receipt["status"] == "inconsistent":
        add_operational_alert(
            snapshot,
            "audit_integrity_failed",
            "critical",
            "Previously observed audit evidence differs from the independent checkpoint.",
            "Preserve all evidence and request independent security review.",
        )


def check_runtime_grants(db, snapshot):
    try:
        with db.begin_nested():
            verify_current_runtime_role(db.connection())
    except (SQLAlchemyError, RuntimeError, ValueError):
        add_operational_alert(
            snapshot,
            "runtime_grants_unverified",
            "critical",
            "Required restricted database grant verification failed.",
            "Review the authenticated runtime login and approved grant contract independently.",
        )


def collect_and_publish(args):
    try:
        with SessionLocal() as db:
            configure_monitor_transaction(db)
            snapshot = operational_snapshot(db)
            if args.require_wal_archive:
                try:
                    # A failed optional probe must not discard the already
                    # collected business snapshot.
                    with db.begin_nested():
                        check_wal_archiver(db, snapshot, args.max_wal_archive_age_seconds)
                except SQLAlchemyError:
                    preserve_alerts(snapshot, WAL_CODES[1:])
                    add_operational_alert(
                        snapshot,
                        "wal_archive_unavailable",
                        "critical",
                        "Required WAL archive status unavailable.",
                        "Check database connectivity and archive status permissions.",
                    )
            if args.require_runtime_grants:
                check_runtime_grants(db, snapshot)
    except Exception:  # noqa: BLE001 - preserve alerts on any unavailable snapshot
        snapshot = {
            "status": "unavailable",
            "alerts": [
                {
                    "code": "database_unavailable",
                    "severity": "critical",
                    "message": "Operational snapshot unavailable.",
                    "action": "Check database connectivity and schema readiness.",
                }
            ],
        }
    if args.recovery_health_file:
        add_recovery_health(
            snapshot,
            args.recovery_health_file,
            args.max_recovery_health_age_seconds,
            int(time.time()),
            require_key=args.require_recovery_key_check,
            require_measured_rehearsal=args.require_measured_recovery_rehearsal,
            expected_binding_file=args.recovery_generation_binding_file,
        )
    else:
        preserve_alerts(snapshot, RECOVERY_CODES)
    if args.retention_health_file:
        add_retention_health(
            snapshot,
            args.retention_health_file,
            args.max_recovery_health_age_seconds,
            int(time.time()),
        )
    else:
        preserve_alerts(snapshot, RETENTION_CODES)
    if args.stack_health_file:
        add_stack_health(
            snapshot,
            args.stack_health_file,
            args.max_recovery_health_age_seconds,
            int(time.time()),
            require_key=args.require_stack_key_check,
            require_point=args.require_stack_point_witness,
            require_measured_rehearsal=args.require_measured_stack_rehearsal,
            expected_binding_file=args.stack_generation_binding_file,
        )
    else:
        preserve_alerts(snapshot, STACK_CODES)
    if args.audit_health_file:
        add_audit_health(
            snapshot,
            args.audit_health_file,
            args.max_audit_health_age_seconds,
            int(time.time()),
            require_anchor=args.require_anchored_audit_checkpoint,
        )
    else:
        preserve_alerts(snapshot, AUDIT_CODES)
    if not args.require_wal_archive:
        preserve_alerts(snapshot, WAL_CODES)
    if not args.require_runtime_grants:
        preserve_alerts(snapshot, ("runtime_grants_unverified",))
    if args.state_file or args.outbox_file:
        try:
            if args.outbox_file:
                pending = update_outbox(args.outbox_file, snapshot, args.repeat_seconds)
                snapshot["pending_events"] = pending
                snapshot["handoff"] = handoff_summary(
                    pending, int(time.time()), args.max_unacknowledged_seconds
                )
            else:
                snapshot["transitions"] = update_state(
                    args.state_file, snapshot, args.repeat_seconds
                )
        except (OSError, ValueError):
            snapshot["state_error"] = (
                "Unable to update monitor state; inspect the private state directory."
            )
            print(json.dumps(snapshot))
            return 2
    print(json.dumps(snapshot))
    return (
        2
        if snapshot["status"] == "unavailable"
        or snapshot.get("handoff", {}).get("status") == "overdue"
        else 1
        if snapshot["alerts"]
        or snapshot.get("pending_events")
        or snapshot.get("unconfirmed_alert_codes")
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())
