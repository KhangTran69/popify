"""Extract identifier-free signed receipt timings from disposable Compose API logs."""

import argparse
import json
import math
import sys
from pathlib import Path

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
    phase_maxima = {}
    for line in lines:
        record = decode(line)
        if not record or (
            record.get("event"),
            record.get("method"),
            record.get("route"),
            record.get("status"),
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
        if phases is not None and duration is not None and abs(sum(phases.values()) - duration) > 1:
            phases = None
        if phases is None or duration is None:
            invalid += 1
        if phases is not None and duration is not None:
            for label, value in phases.items():
                previous = phase_maxima.get(label)
                if previous is None or value > previous["duration_ms"]:
                    phase_maxima[label] = {"ordinal": count, "duration_ms": value}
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
        "phase_maxima": phase_maxima,
    }


def expected_receipts(lines):
    """Require exactly one valid workload summary with a positive order count."""
    prefix = "SCHEDULED WORKLOAD "
    counts = []
    for line in lines:
        if line.startswith(prefix):
            try:
                count = json.loads(line[len(prefix) :])["orders"]
            except (ValueError, KeyError, TypeError):
                return None
            if type(count) is not int or count <= 0:
                return None
            counts.append(count)
    return counts[0] if len(counts) == 1 else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload-report", type=Path)
    args = parser.parse_args()
    report = collect(sys.stdin)
    if args.workload_report is not None:
        try:
            with args.workload_report.open() as source:
                expected = expected_receipts(source)
        except (OSError, UnicodeError):
            expected = None
        report["expected_receipts"] = expected
        report["complete"] = (
            expected is not None
            and report["receipt_count"] == expected
            and report["invalid_count"] == 0
        )
    print(json.dumps(report, allow_nan=False))
    return 1 if report.get("complete") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
