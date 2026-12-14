"""Relay ordered durable monitor events to a local or explicitly approved HTTPS receiver.

A receiver must durably accept immutable event IDs before acknowledging them.
No external receiver is contacted unless explicitly configured and confirmed.
"""

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import signal
import ssl
import time
from contextlib import contextmanager
from pathlib import Path
from threading import current_thread, main_thread

from scripts.check_operations import (
    atomic_write,
    exclusive_file_lock,
    handoff_summary,
    locked_state,
    private_directory,
    read_private_bytes,
    record_heartbeat,
    strict_json_loads,
    update_outbox,
)
from scripts.delivery_evidence import (
    enforce_selection,
    https_endpoint,
    read_binding_key,
    receiver_binding,
    require_restored_handoff_released,
    valid_binding,
)
from scripts.delivery_evidence import record as record_delivery


class TemporaryDeliveryError(Exception):
    """Retry the same immutable event ID after durable backoff."""


class BlockedDeliveryError(Exception):
    """Require an operator to correct the receiver before resuming."""


def event_bytes(event):
    return (json.dumps(event, sort_keys=True, ensure_ascii=True) + "\n").encode()


# External delivery is a deliberately smaller, static schema. Never send
# message/action text or arbitrary fields from a durable local state file.
REMOTE_SEVERITIES = {
    **{
        f"worker_{number}_{state}": "warning"
        for number in (1, 2, 3)
        for state in ("stale", "failed")
    },
    **{
        f"{queue}_{state}": "warning"
        for queue in ("orders", "support", "actions")
        for state in ("overdue", "exhausted", "invalid_timestamps")
    },
    "human_review_overdue": "warning",
    "human_review_invalid_timestamps": "warning",
    "started_execution_unresolved": "critical",
    "uncertain_actions": "critical",
    "reconciliation_integrity_failed": "critical",
    "approval_subject_integrity_failed": "critical",
    "execution_record_integrity_failed": "critical",
    "database_unavailable": "critical",
    "selected_store_scope_conflict": "critical",
    "scheduler_watchdog_unavailable": "critical",
    "runtime_grants_unverified": "critical",
    "wal_archive_unavailable": "critical",
    "wal_archive_failed": "critical",
    "wal_archive_stale": "warning",
    "recovery_health_stale": "critical",
    "recovery_chain_failed": "critical",
    "recovery_redundancy_failed": "critical",
    "recovery_rehearsal_failed": "critical",
    "recovery_key_unusable": "critical",
    "stack_health_stale": "critical",
    "stack_chain_failed": "critical",
    "stack_redundancy_failed": "critical",
    "stack_rehearsal_failed": "critical",
    "stack_key_unusable": "critical",
    "recovery_key_check_unavailable": "critical",
    "stack_key_check_unavailable": "critical",
    "stack_point_witness_unavailable": "critical",
    "stack_point_stale": "critical",
    "retention_health_stale": "critical",
    "retention_inventory_failed": "critical",
    "retention_redundancy_failed": "critical",
    "retention_key_referenced": "critical",
    "audit_health_stale": "critical",
    "audit_integrity_failed": "critical",
}


def remote_event_bytes(event):
    event_id, code = event.get("event_id"), event.get("code")
    transition, observed = event.get("transition"), event.get("observed_at_epoch")
    if (
        not isinstance(event_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", event_id)
        or not isinstance(code, str)
        or code not in REMOTE_SEVERITIES
        or transition not in ("opened", "reminder", "resolved")
        or type(observed) is not int
        or not 0 <= observed <= 2**53 - 1
    ):
        raise BlockedDeliveryError("Invalid external alert metadata")
    return event_bytes(
        {
            "event_id": event_id,
            "code": code,
            "severity": REMOTE_SEVERITIES[code],
            "transition": transition,
            "observed_at_epoch": observed,
        }
    )


@contextmanager
def receipt_deadline(seconds):
    """Bound a synchronous CLI delivery, including a trickling TLS receipt.

    Refuse to replace an unrelated process timer or run outside the main
    thread. Host supervisor timeouts remain necessary for uninterruptible
    OS calls and whole-process termination.
    """
    if current_thread() is not main_thread() or not hasattr(signal, "setitimer"):
        raise BlockedDeliveryError("Receiver deadline requires a supported main-thread host")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise BlockedDeliveryError("Receiver deadline conflicts with existing host timer")
    previous = signal.getsignal(signal.SIGALRM)

    def expired(_signum, _frame):
        raise TemporaryDeliveryError("Receiver acknowledgement deadline exceeded")

    signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class HTTPSReceiptSink:
    """Direct verified TLS; no redirects, ambient proxy or response-body logging."""

    def __init__(self, url, token, *, ca_file=None, deadline_seconds=15):
        if not 1 <= deadline_seconds <= 60:
            raise ValueError("Invalid acknowledgement deadline")
        self.deadline_seconds = deadline_seconds
        self.host, self.port, self.path = https_endpoint(url)
        if not isinstance(token, str) or not re.fullmatch(
            r"[A-Za-z0-9._~+/-]{16,512}={0,2}", token
        ):
            raise ValueError("Invalid receiver credential")
        self.token = token
        self.context = ssl.create_default_context(cafile=ca_file)

    def __call__(self, event):
        with receipt_deadline(self.deadline_seconds):
            self.deliver(event)

    def deliver(self, event):
        data = remote_event_bytes(event)
        event_id = event["event_id"]
        digest = hashlib.sha256(data).hexdigest()
        if len(data) > 16384 or not re.fullmatch(r"[0-9a-f]{32}", event_id):
            raise BlockedDeliveryError("Invalid alert event")
        connection = http.client.HTTPSConnection(
            self.host, self.port, timeout=5, context=self.context
        )
        try:
            connection.request(
                "POST",
                self.path,
                body=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.token,
                    "Idempotency-Key": event_id,
                    "Accept": "application/json",
                },
            )
            response = connection.getresponse()
            if response.status in (408, 425, 429) or 500 <= response.status <= 599:
                raise TemporaryDeliveryError("Receiver temporarily unavailable")
            if response.status not in (200, 201):
                raise BlockedDeliveryError("Receiver rejected delivery")
            if response.getheader("Transfer-Encoding") is not None:
                raise BlockedDeliveryError("Unexpected receipt framing")
            if (
                len(
                    [
                        value
                        for name, value in response.getheaders()
                        if name.lower() == "content-length"
                    ]
                )
                != 1
            ):
                raise BlockedDeliveryError("Ambiguous receipt framing")
            length = response.getheader("Content-Length", "")
            if (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 4
                or not 1 <= int(length) <= 4096
            ):
                raise BlockedDeliveryError("Invalid receipt size")
            try:
                raw = response.read(int(length))
                if len(raw) != int(length):
                    raise TemporaryDeliveryError("Incomplete receiver receipt")
                receipt = strict_json_loads(raw)
            except (UnicodeError, ValueError):
                raise BlockedDeliveryError("Invalid receipt") from None
            if receipt != {"event_id": event_id, "sha256": digest}:
                raise BlockedDeliveryError("Receipt does not match event")
        except ssl.SSLCertVerificationError:
            raise BlockedDeliveryError("Receiver TLS verification failed") from None
        except (OSError, http.client.HTTPException):
            raise TemporaryDeliveryError("Receiver connection failed") from None
        finally:
            connection.close()


def read_receiver_token(path):
    path = Path(path)
    private_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return read_private_bytes(fd, 1024).decode("ascii").rstrip("\r\n")
    finally:
        os.close(fd)


class LocalReceiptSink:
    def __init__(self, directory):
        self.directory = Path(directory)
        info = private_directory(self.directory)
        self.directory_identity = (info.st_dev, info.st_ino)

    def require_directory(self, fd):
        named = private_directory(self.directory)
        actual = os.fstat(fd)
        if (named.st_dev, named.st_ino) != self.directory_identity or (
            actual.st_dev,
            actual.st_ino,
        ) != self.directory_identity:
            raise OSError("Receipt storage directory changed")

    def __call__(self, event):
        event_id = event.get("event_id", "")
        if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-f]{32}", event_id):
            raise ValueError("Invalid event ID")
        data = event_bytes(event)
        if len(data) > 16384:
            raise ValueError("Invalid receipt size")
        destination = event_id + ".json"
        directory = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        temporary = None
        try:
            self.require_directory(directory)
            name = ".receipt-" + secrets.token_hex(16)
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            temporary = name
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                published = os.fstat(handle.fileno())
            try:
                os.link(
                    temporary,
                    destination,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
            except FileExistsError:
                # Replay is accepted only for the same immutable receipt.
                fd = os.open(
                    destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
                try:
                    # An interrupted no-clobber publication can leave a private
                    # temporary hardlink. Identical durable receipts are retained.
                    try:
                        existing = read_private_bytes(fd, 16384, single_link=False)
                    except ValueError:
                        raise ValueError("Conflicting receipt") from None
                    if existing != data:
                        raise ValueError("Conflicting receipt")
                    os.fsync(fd)
                    published = os.fstat(fd)
                finally:
                    os.close(fd)
            os.unlink(temporary, dir_fd=directory)
            temporary = None
            os.fsync(directory)
            named = os.stat(destination, dir_fd=directory, follow_symlinks=False)
            if (named.st_dev, named.st_ino) != (published.st_dev, published.st_ino):
                raise OSError("Receipt identity changed before acknowledgement")
            self.require_directory(directory)
        finally:
            try:
                if temporary is not None:
                    os.unlink(temporary, dir_fd=directory)
            finally:
                os.close(directory)


def current_head_matches(pending, event):
    if not pending or pending[0]["event_id"] != event["event_id"]:
        return False
    if pending[0] != event:
        raise ValueError("Pending alert content changed before delivery")
    return True


def event_digest(event):
    return hashlib.sha256(event_bytes(event)).hexdigest()


def retry_matches_event(retry, event):
    return retry.get("event_sha256") in (None, event_digest(event))


def require_retry_receiver(retry, event, binding):
    if (
        retry.get("event_id") == event["event_id"]
        and retry.get("version") == 3
        and (binding is None or not hmac.compare_digest(retry["receiver_binding"], binding))
    ):
        raise ValueError("Receiver differs from durable selection in retry evidence")


def relay_pending(outbox, sink, *, limit=100):
    if not 1 <= limit <= 500:
        raise ValueError("Invalid relay limit")
    path = Path(outbox)
    with exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0):
        if require_restored_handoff_released(path, None) is not None:
            raise ValueError("Restored handoff requires the receipt-verifying retry relay")
        enforce_selection(path, None)
        events = update_outbox(path)
        if events:
            with locked_state(path.with_name(path.name + ".retry.json")) as (_, previous):
                require_retry_receiver(retry_record(previous), events[0], None)
        delivered = 0
        for event in events[:limit]:
            if not current_head_matches(update_outbox(path), event):
                break
            sink(event.copy())
            update_outbox(path, acknowledge=event["event_id"], expected_event=event)
            delivered += 1
        return delivered


def retry_record(previous):
    if previous is None:
        return {}
    if (
        isinstance(previous, dict)
        and set(previous) == {"version"}
        and type(previous["version"]) is int
        and previous["version"] == 1
    ):
        return {}
    fields = {"version", "event_id", "attempts", "next_attempt_epoch", "reason"}
    if isinstance(previous, dict) and previous.get("version") in (2, 3):
        fields.add("event_sha256")
    if isinstance(previous, dict) and previous.get("version") == 3:
        fields.add("receiver_binding")
    if (
        not isinstance(previous, dict)
        or set(previous) != fields
        or type(previous["version"]) is not int
        or previous["version"] not in (1, 2, 3)
        or not isinstance(previous["event_id"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", previous["event_id"])
        or type(previous["attempts"]) is not int
        or not 1 <= previous["attempts"] <= 1000000
        or type(previous["next_attempt_epoch"]) is not int
        or not 0 <= previous["next_attempt_epoch"] <= 2**53 - 1
        or previous["reason"] not in ("in_flight", "temporary", "blocked")
    ):
        raise ValueError("Invalid relay retry state")
    if previous["version"] in (2, 3) and (
        not isinstance(previous["event_sha256"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", previous["event_sha256"])
    ):
        raise ValueError("Invalid relay retry digest")
    if previous["version"] == 3 and not valid_binding(previous["receiver_binding"]):
        raise ValueError("Invalid relay retry receiver binding")
    return previous


def write_retry(path, value):
    """Serialize retry publication with independent watchdog readers."""
    retry_record(value)
    with locked_state(path) as (target, previous):
        retry_record(previous)
        atomic_write(target, value)


def relay_with_retry(
    outbox,
    sink,
    *,
    limit=10,
    retry_blocked=False,
    now=None,
    max_unacknowledged_seconds=900,
    record_completion=False,
    record_delivery_evidence=False,
    delivery_binding_key=None,
):
    """Persist the retry before attempting delivery; never advance past a failed head.

    A process crash after receipt but before acknowledgement reuses the same ID.
    The receiver is responsible for durable idempotency across requests.
    """
    if not 1 <= limit <= 500:
        raise ValueError("Invalid relay limit")
    if not 60 <= max_unacknowledged_seconds <= 86400:
        raise ValueError("Invalid escalation threshold")
    clock = now if now is not None else time.time
    kind = None
    if record_delivery_evidence:
        if isinstance(sink, HTTPSReceiptSink):
            kind = "https"
        elif isinstance(sink, LocalReceiptSink):
            kind = "local"
        else:
            raise ValueError("Delivery evidence requires an actual receipt sink")
    binding = None
    if delivery_binding_key is not None:
        if kind != "https":
            raise ValueError("Receiver binding requires recorded HTTPS delivery")
        binding = receiver_binding(delivery_binding_key, (sink.host, sink.port, sink.path))
    path = Path(outbox)
    retry_path = path.with_name(path.name + ".retry.json")
    with exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0):
        hold = require_restored_handoff_released(path, binding)
        if hold is not None and (
            kind not in ("local", "https")
            or (binding is None and kind != "local")
            or (binding is not None and kind != "https")
        ):
            raise ValueError("Restored handoff requires matching verified receipt delivery")
        with locked_state(retry_path) as (_, previous):
            retry = retry_record(previous)
        delivered = 0
        status = "clear"
        events = update_outbox(path)
        if events:
            require_retry_receiver(retry, events[0], binding)
        enforce_selection(
            path,
            binding,
            initialize=True,
            unresolved_retry=bool(events and retry.get("event_id") == events[0]["event_id"]),
        )
        for event in events[:limit]:
            current = int(clock())
            # A manual receipt acknowledgement can advance the head while
            # the relay is waiting. Re-read before attempting a queued event.
            live = update_outbox(path)
            if not current_head_matches(live, event):
                status = "pending" if live else "clear"
                break
            if retry.get("event_id") != event["event_id"]:
                retry = {}
            elif not retry_matches_event(retry, event):
                raise ValueError("Pending alert no longer matches durable retry evidence")
            if retry.get("reason") == "blocked" and not retry_blocked:
                status = "blocked"
                break
            deadline = retry.get("next_attempt_epoch", 0)
            if retry.get("reason") != "blocked" and deadline > current:
                # A wall-clock rollback must not defer delivery for hours or
                # years. Persist a bounded replacement before exiting.
                if deadline - current > 300:
                    retry["next_attempt_epoch"] = current + 300
                    write_retry(retry_path, retry)
                status = "deferred"
                break
            attempts = min(retry.get("attempts", 0) + 1, 1000000)
            delay = min(300, 5 * 2 ** min(attempts - 1, 6))
            retry = {
                "version": 2,
                "event_id": event["event_id"],
                "event_sha256": event_digest(event),
                "attempts": attempts,
                "next_attempt_epoch": current + delay,
                "reason": "in_flight",
            }
            if binding is not None:
                retry.update(version=3, receiver_binding=binding)
            write_retry(retry_path, retry)
            try:
                sink(event.copy())
            except (TemporaryDeliveryError, OSError):
                retry["reason"] = "temporary"
                retry["next_attempt_epoch"] = int(clock()) + delay
                write_retry(retry_path, retry)
                status = "temporary_failure"
                break
            except (BlockedDeliveryError, ValueError):
                retry["reason"] = "blocked"
                write_retry(retry_path, retry)
                status = "blocked"
                break
            if kind is not None:
                # Persist observation before removing the durable head. Failure
                # leaves the same immutable event available for idempotent retry.
                if binding is None:
                    record_delivery(path, kind, int(clock()))
                else:
                    record_delivery(path, kind, int(clock()), binding=binding)
            update_outbox(path, acknowledge=event["event_id"], expected_event=event)
            delivered += 1
            retry = {}
            write_retry(retry_path, {"version": 1})
        remaining = update_outbox(path)
        # A manual acknowledgement may have advanced the head. Never report
        # obsolete retry metadata for the new event.
        if not remaining or retry.get("event_id") != remaining[0]["event_id"]:
            if retry:
                write_retry(retry_path, {"version": 1})
            retry = {}
            status = "pending" if remaining else "clear"
        elif status == "clear":
            status = "pending"
        result = {
            "status": status,
            "delivered": delivered,
            "pending_count": len(remaining),
            "attempts": retry.get("attempts", 0),
            "next_attempt_epoch": retry.get("next_attempt_epoch"),
            "handoff": handoff_summary(remaining, int(clock()), max_unacknowledged_seconds),
        }
        if record_completion:
            record_heartbeat(path, "relay", relay_exit_code(result), now=int(clock()))
        return result


def relay_exit_code(result):
    if (
        result["status"] in ("blocked", "temporary_failure")
        or result["handoff"]["status"] == "overdue"
    ):
        return 2
    return 1 if result["pending_count"] else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox-file", required=True)
    receiver = parser.add_mutually_exclusive_group(required=True)
    receiver.add_argument("--receipt-dir")
    receiver.add_argument("--https-url")
    parser.add_argument("--receiver-token-file")
    parser.add_argument("--ca-file")
    parser.add_argument("--confirm-approved-receiver", action="store_true")
    parser.add_argument(
        "--retry-blocked", action="store_true", help="resume after correcting a blocked receiver"
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--record-heartbeat", action="store_true")
    parser.add_argument("--record-delivery-evidence", action="store_true")
    parser.add_argument("--delivery-binding-key-file")
    parser.add_argument("--max-unacknowledged-seconds", type=int, default=900)
    args = parser.parse_args(argv)
    if args.delivery_binding_key_file and not (args.https_url and args.record_delivery_evidence):
        parser.error("Receiver binding requires recorded HTTPS delivery")
    limit = args.limit if args.limit is not None else (10 if args.https_url else 100)
    if args.https_url:
        if (
            not args.confirm_approved_receiver
            or not args.receiver_token_file
            or not 1 <= limit <= 20
        ):
            parser.error(
                "HTTPS requires explicit receiver confirmation, a private token file and limit 1–20"
            )
    elif args.receiver_token_file or args.ca_file or args.confirm_approved_receiver:
        parser.error("Receiver credentials and confirmation require --https-url")
    try:
        sink = (
            HTTPSReceiptSink(
                args.https_url, read_receiver_token(args.receiver_token_file), ca_file=args.ca_file
            )
            if args.https_url
            else LocalReceiptSink(args.receipt_dir)
        )
        result = relay_with_retry(
            args.outbox_file,
            sink,
            limit=limit,
            retry_blocked=args.retry_blocked,
            max_unacknowledged_seconds=args.max_unacknowledged_seconds,
            record_completion=args.record_heartbeat,
            record_delivery_evidence=args.record_delivery_evidence,
            delivery_binding_key=(
                read_binding_key(args.delivery_binding_key_file)
                if args.delivery_binding_key_file
                else None
            ),
        )
    except (OSError, ValueError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Alert relay unavailable; inspect private state and approved receiver configuration.",
                }
            )
        )
        return 2
    print(json.dumps(result))
    return relay_exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
