"""Independent local watchdog for completed monitor and relay schedules.

No database query, provider call, alert acknowledgement or state repair.
Route exit 2 through an independently owned scheduler escalation path.
"""

import argparse
import hmac
import json
import time
from pathlib import Path

from scripts.check_operations import (
    MonitorLockBusy,
    exclusive_file_lock,
    handoff_summary,
    locked_state,
    update_outbox,
    validate_heartbeat,
    validate_outbox,
)
from scripts.delivery_evidence import (
    evidence_path,
    expected_receiver_binding,
    restore_hold_path,
    selected_receiver_status,
    selection_path,
)
from scripts.delivery_evidence import inspect as inspect_delivery
from scripts.relay_alerts import require_retry_receiver, retry_matches_event, retry_record
from scripts.watchdog_history import policy_binding, publish_policy, read_policy, record, schedule


def heartbeat_status(path, component, now, maximum_age):
    try:
        with locked_state(path) as (_, data):
            validate_heartbeat(data, component)
        age = now - data["completed_at_epoch"]
        if age < 0:
            raise ValueError("Future heartbeat")
    except (OSError, ValueError):
        return {"status": "unavailable", "age_seconds": None, "exit_code": None}
    return {
        "status": "stale" if age > maximum_age else "failed" if data["exit_code"] == 2 else "fresh",
        "age_seconds": age,
        "exit_code": data["exit_code"],
    }


def relay_retry_status(outbox, pending, expected_binding=None):
    """Observe durable retry state without taking the relay's long-lived lock."""
    path = outbox.with_name(outbox.name + ".retry.json")
    try:
        with locked_state(path) as (_, previous):
            retry = retry_record(previous)
    except (OSError, ValueError):
        return {"status": "unavailable", "attempts": None}
    if not pending or retry.get("event_id") != pending[0]["event_id"]:
        return {"status": "clear", "attempts": 0}
    if not retry_matches_event(retry, pending[0]):
        return {"status": "unavailable", "attempts": None}
    try:
        require_retry_receiver(retry, pending[0], expected_binding)
    except ValueError:
        return {"status": "unavailable", "attempts": None}
    status = retry["reason"]
    if status == "in_flight":
        # The caller holds the outbox lock. Never wait for the relay lock:
        # an active sender may need the outbox to acknowledge its receipt.
        relay_lock = outbox.with_name(outbox.name + ".relay.lock")
        try:
            with exclusive_file_lock(relay_lock, wait_seconds=0, create=False):
                status = "interrupted"
        except MonitorLockBusy:
            pass
        except (OSError, ValueError):
            return {"status": "unavailable", "attempts": None}
    return {"status": status, "attempts": retry["attempts"]}


def inspect(
    outbox,
    *,
    max_monitor_age,
    max_relay_age,
    max_pending_age,
    now=None,
    required_delivery_kind=None,
    max_delivery_age=None,
    delivery_binding=None,
):
    if any(
        type(age) is not int or not 60 <= age <= 86400
        for age in (max_monitor_age, max_relay_age, max_pending_age)
    ):
        raise ValueError("Watchdog ages must be between 60 and 86400 seconds")
    now = int(time.time()) if now is None else now
    if type(now) is not int or not 0 <= now <= 2**53 - 1:
        raise ValueError("Invalid watchdog clock")
    outbox = Path(outbox)
    monitor = heartbeat_status(
        outbox.with_name(outbox.name + ".monitor.heartbeat.json"),
        "monitor",
        now,
        max_monitor_age,
    )
    relay = heartbeat_status(
        outbox.with_name(outbox.name + ".relay.heartbeat.json"), "relay", now, max_relay_age
    )
    try:
        with locked_state(outbox) as (_, data):
            validate_outbox(data)
            if any(event["observed_at_epoch"] > now for event in data["pending"]):
                raise ValueError("Future alert event")
            handoff = handoff_summary(data["pending"], now, max_pending_age)
            retry = relay_retry_status(outbox, data["pending"], delivery_binding)
    except (OSError, ValueError):
        handoff = {"status": "unavailable", "pending_count": None, "oldest_pending_seconds": None}
        retry = {"status": "unavailable", "attempts": None}
    failed = (
        monitor["status"] != "fresh"
        or relay["status"] != "fresh"
        or handoff["status"] in ("overdue", "unavailable")
        or retry["status"] in ("temporary", "blocked", "interrupted", "unavailable")
    )
    delivery = None
    if (
        required_delivery_kind is not None
        or max_delivery_age is not None
        or delivery_binding is not None
    ):
        delivery = inspect_delivery(
            outbox, required_delivery_kind, now, max_delivery_age, expected_binding=delivery_binding
        )
        failed = failed or delivery["status"] != "observed"
    receiver_selection = selected_receiver_status(outbox, delivery_binding)
    failed = failed or receiver_selection == "unavailable"
    attention = monitor["exit_code"] == 1 or relay["exit_code"] == 1 or handoff["pending_count"]
    return {
        "status": "unavailable" if failed else "attention" if attention else "healthy",
        "monitor": monitor,
        "relay": relay,
        "handoff": handoff,
        "relay_retry": retry,
        "receiver_selection": receiver_selection,
        **({"delivery_evidence": delivery} if delivery is not None else {}),
    }


ESCALATION_CODE = "scheduler_watchdog_unavailable"


def outbox_paths(outbox):
    path = Path(outbox)
    paths = [
        path,
        evidence_path(path),
        selection_path(path),
        restore_hold_path(path),
        path.with_name(path.name + ".retry.json"),
        path.with_name(path.name + ".relay.lock"),
        path.with_name(path.name + ".poll.lock"),
        path.with_name(path.name + ".watchdog.lock"),
        path.with_name(path.name + ".monitor.heartbeat.json"),
        path.with_name(path.name + ".relay.heartbeat.json"),
    ]
    return {item.resolve() for item in paths} | {
        item.with_name(item.name + ".lock").resolve() for item in paths
    }


def validate_escalation_paths(primary, escalation, protected=()):
    """Reject overlapping custody before any operational state is written."""
    primary, escalation = Path(primary), Path(escalation)
    if primary.parent.resolve() == escalation.parent.resolve():
        raise ValueError("Escalation requires a separate private directory")
    protected_names = outbox_paths(primary)
    for path in protected:
        path = Path(path)
        protected_names.update((path.resolve(), path.with_name(path.name + ".lock").resolve()))
    if outbox_paths(escalation) & protected_names:
        raise ValueError("Escalation must not alias selected evidence")


def publish_escalation(primary, escalation, result, *, repeat_seconds=900, protected=()):
    """Publish a separate durable alert; never modify or acknowledge the primary."""
    validate_escalation_paths(primary, escalation, protected)
    if not 60 <= repeat_seconds <= 86400:
        raise ValueError("Invalid escalation reminder interval")
    status = result["status"]
    if status not in ("healthy", "attention", "unavailable"):
        raise ValueError("Invalid watchdog status")
    snapshot = {"status": status, "alerts": []}
    if status == "unavailable":
        snapshot["alerts"].append(
            {
                "code": ESCALATION_CODE,
                "severity": "critical",
                "message": "Primary scheduler, delivery or recovery observation is unavailable.",
                "action": "Use the independent incident owner; preserve the primary alert evidence.",
            }
        )
    elif status == "attention":
        snapshot["preserve_codes"] = [ESCALATION_CODE]
    pending = update_outbox(escalation, snapshot, repeat_seconds, allowed_codes={ESCALATION_CODE})
    return {"pending_count": len(pending), "status": snapshot["status"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox-file", required=True)
    parser.add_argument("--max-monitor-age-seconds", type=int, required=True)
    parser.add_argument("--max-relay-age-seconds", type=int, required=True)
    parser.add_argument("--max-pending-age-seconds", type=int, required=True)
    parser.add_argument("--required-delivery-kind", choices=("local", "https"))
    parser.add_argument("--max-delivery-age-seconds", type=int)
    parser.add_argument("--expected-delivery-url-file")
    parser.add_argument("--delivery-binding-key-file")
    parser.add_argument("--escalation-outbox-file")
    parser.add_argument("--escalation-repeat-seconds", type=int, default=900)
    parser.add_argument("--history-file")
    parser.add_argument("--history-policy-key-file")
    parser.add_argument("--expected-history-policy-file")
    parser.add_argument("--publish-history-policy", action="store_true")
    parser.add_argument("--confirm-approved-history-policy", action="store_true")
    parser.add_argument("--history-scope", choices=("synthetic", "operator_supplied"))
    parser.add_argument("--history-start-epoch", type=int)
    parser.add_argument("--history-end-epoch", type=int)
    parser.add_argument("--history-interval-seconds", type=int)
    args = parser.parse_args(argv)
    if (args.required_delivery_kind is None) != (args.max_delivery_age_seconds is None):
        parser.error("Required delivery evidence needs both kind and maximum age")
    binding_files = (args.expected_delivery_url_file, args.delivery_binding_key_file)
    if any(binding_files) and (not all(binding_files) or args.required_delivery_kind != "https"):
        parser.error("Bound receiver evidence needs both private files and required HTTPS kind")
    fields = (
        args.history_scope,
        args.history_start_epoch,
        args.history_end_epoch,
        args.history_interval_seconds,
    )
    if (args.history_file and any(value is None for value in fields)) or (
        not args.history_file and any(value is not None for value in fields)
    ):
        parser.error("History recording requires a file and complete observation window")
    policy_files = (args.history_policy_key_file, args.expected_history_policy_file)
    if any(policy_files) and (not all(policy_files) or not args.history_file):
        parser.error("Bound history requires a history file, policy key and selected expectation")
    if args.publish_history_policy != args.confirm_approved_history_policy or (
        args.publish_history_policy and not all(policy_files)
    ):
        parser.error(
            "Publishing a selected policy requires explicit approval and both private files"
        )
    if args.publish_history_policy and args.escalation_outbox_file:
        parser.error("Policy publication cannot publish operational escalation")
    protected = [path for path in (*binding_files, *policy_files, args.history_file) if path]
    if args.escalation_outbox_file:
        try:
            validate_escalation_paths(args.outbox_file, args.escalation_outbox_file, protected)
            escalation = Path(args.escalation_outbox_file)
            lock = escalation.with_name(escalation.name + ".watchdog.lock")
            # Serialize observation through publication so an older healthy
            # result cannot resolve an incident opened by a newer observer.
            with exclusive_file_lock(lock, wait_seconds=0):
                validate_escalation_paths(args.outbox_file, escalation, protected)
                return observe_and_escalate(args, binding_files, policy_files, fields, protected)
        except (OSError, ValueError):
            print(json.dumps({"status": "unavailable"}))
            return 2
    return observe_and_escalate(args, binding_files, policy_files, fields, protected)


def observe_and_escalate(args, binding_files, policy_files, fields, protected):
    try:
        now = int(time.time())
        receiver = expected_receiver_binding(*binding_files) if all(binding_files) else None
        history_binding = None
        if args.history_file:
            outbox = Path(args.outbox_file)
            protected_names = outbox_paths(outbox)
            inputs = [Path(path).resolve() for path in (*binding_files, *policy_files) if path]
            history = Path(args.history_file)
            history_names = {history.resolve(), history.with_name(history.name + ".lock").resolve()}
            if (
                history_names & (protected_names | set(inputs))
                or protected_names & set(inputs)
                or len(inputs) != len(set(inputs))
            ):
                raise ValueError("History and its policy inputs must not alias scheduler evidence")
            window = schedule(*fields)
            if all(policy_files):
                if any(
                    not 60 <= age <= 86400
                    for age in (
                        args.max_monitor_age_seconds,
                        args.max_relay_age_seconds,
                        args.max_pending_age_seconds,
                    )
                ) or (
                    args.max_delivery_age_seconds is not None
                    and not 60 <= args.max_delivery_age_seconds <= 366 * 86400
                ):
                    raise ValueError("Invalid selected watchdog ages")
                history_binding = policy_binding(
                    policy_files[0],
                    window,
                    outbox,
                    {
                        "monitor_age": args.max_monitor_age_seconds,
                        "relay_age": args.max_relay_age_seconds,
                        "pending_age": args.max_pending_age_seconds,
                        "delivery_kind": args.required_delivery_kind,
                        "delivery_age": args.max_delivery_age_seconds,
                        "receiver_binding": receiver,
                    },
                )
                if args.publish_history_policy:
                    publish_policy(policy_files[1], history_binding, window)
                    print(json.dumps({"status": "published", "gate_decision": "not_evaluated"}))
                    return 0
                expected, selected_window = read_policy(policy_files[1])
                if (
                    selected_window is not None and selected_window != window
                ) or not hmac.compare_digest(history_binding, expected):
                    raise ValueError("Watchdog policy differs from selected expectation")
        result = inspect(
            args.outbox_file,
            max_monitor_age=args.max_monitor_age_seconds,
            max_relay_age=args.max_relay_age_seconds,
            max_pending_age=args.max_pending_age_seconds,
            now=now,
            required_delivery_kind=args.required_delivery_kind,
            max_delivery_age=args.max_delivery_age_seconds,
            delivery_binding=receiver,
        )
        if args.history_file:
            record(args.history_file, window, now, result["status"], binding=history_binding)
    except (OSError, ValueError):
        # A missing binding, invalid history or failed observation must not
        # silently bypass durable escalation or close an existing incident.
        result = {"status": "unavailable"}
    if args.escalation_outbox_file:
        try:
            result["escalation"] = publish_escalation(
                args.outbox_file,
                args.escalation_outbox_file,
                result,
                repeat_seconds=args.escalation_repeat_seconds,
                protected=protected,
            )
        except (OSError, ValueError):
            print(json.dumps({"status": "unavailable"}))
            return 2
    print(json.dumps(result, sort_keys=True))
    return {"healthy": 0, "attention": 1, "unavailable": 2}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
