"""Extract identifier-free signed receipt timings from disposable Compose API logs."""

import json
import math
import sys

from app.intake_timing import STAGES

LABELS = tuple(label for _, label in STAGES) + ("response_headers",)


def number(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max and math.isfinite(value)


def decode(line):
    try:
        record = json.loads(line)
        if isinstance(record, dict) and record.get("event") == "log_record":
            if record.get("logger") != "commerceops":
                return None
            record = json.loads(record["message"])
    except (ValueError, KeyError, TypeError):
        return None
    return record if isinstance(record, dict) else None


def collect(lines):
    count = invalid = 0
    first = slowest = None
    for line in lines:
        record = decode(line)
        if not record or (
            record.get("event"), record.get("method"), record.get("route"), record.get("status")
        ) != ("http_request", "POST", "/webhooks/shopify/orders", 202):
            continue
        count += 1
        duration = record.get("duration_ms")
        phases = record.get("webhook_phases_ms")
        if not (
            isinstance(phases, dict)
            and set(phases) == set(LABELS)
            and all(number(value) for value in phases.values())
        ):
            phases = None
        if not number(duration):
            duration = None
        if phases is None or duration is None:
            invalid += 1
        sample = {"ordinal": count, "duration_ms": duration, "phases_ms": phases}
        if first is None:
            first = sample
        if duration is not None and (slowest is None or duration > slowest["duration_ms"]):
            slowest = sample
    return {
        "status": "observed" if count else "no_observations",
        "receipt_count": count,
        "invalid_count": invalid,
        "first": first,
        "slowest": slowest,
    }


if __name__ == "__main__":
    print(json.dumps(collect(sys.stdin), allow_nan=False))
