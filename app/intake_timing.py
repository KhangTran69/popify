"""Fixed-stage monotonic diagnostics for newly committed signed webhook receipts."""

import math
import time

STAGES = (
    ("admission_entered", "middleware_entry"),
    ("admission_granted", "admission"),
    ("body_buffered", "body_receive_and_buffer"),
    ("body_replayed", "buffer_to_body_replay"),
    ("body_ready", "body_replay_to_ready"),
    ("handler_started", "dependency_and_worker_wait"),
    ("validated", "signature_and_validation"),
    ("lock_policy_ready", "db_checkout_and_lock_policy"),
    ("delivery_checked", "delivery_lookup"),
    ("database_checked", "event_replay_check"),
    ("flushed", "delivery_insert"),
    ("audit_staged", "audit_staging"),
    ("audit_flushed", "audit_flush"),
    ("committed", "database_commit"),
)


def mark_scope(scope, stage):
    # No payload, header, path or external identifier becomes a timing label.
    timing = scope.setdefault("state", {}).setdefault("webhook_timing", {})
    timing[stage] = time.monotonic()


def mark(request, stage):
    mark_scope(request.scope, stage)


def phase_durations(started, completed, marks):
    """Return only complete finite monotonic observations, never fabricated zeroes."""
    if not isinstance(marks, dict) or set(marks) != {stage for stage, _ in STAGES}:
        return None
    values = [started, *(marks[stage] for stage, _ in STAGES), completed]
    if any(not math.isfinite(value) for value in values) or any(
        right < left for left, right in zip(values, values[1:], strict=False)
    ):
        return None
    return {
        label: round((right - left) * 1000, 3)
        for label, left, right in zip(
            [*(label for _, label in STAGES), "response_headers"],
            values,
            values[1:],
            strict=False,
        )
    }
