"""Fixed-stage monotonic diagnostics for newly committed signed webhook receipts."""

import math
import time

STAGES = (
    ("body_ready", "admission_and_body"),
    ("handler_started", "dependency_and_worker_wait"),
    ("validated", "signature_and_validation"),
    ("database_checked", "connection_and_replay_lookup"),
    ("flushed", "delivery_insert"),
    ("committed", "audit_and_commit"),
)


def mark(request, stage):
    # No payload, header, path or external identifier becomes a timing label.
    if stage == "body_ready":
        request.state.webhook_timing = {}
    request.state.webhook_timing[stage] = time.monotonic()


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
