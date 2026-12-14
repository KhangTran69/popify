"""Bounded, identifier-free synthetic arrival offsets for disposable workload tests."""

import json
import math

from scripts.benchmark import percentile_ms
from scripts.local_evidence import read_scoped_json

MAX_BYTES = 16384
MAX_ARRIVALS = 100


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate arrival-plan field")
        result[key] = value
    return result


def offsets(values, *, required):
    if (
        not isinstance(values, list)
        or len(values) > MAX_ARRIVALS
        or (required and not values)
        or any(type(value) is not int or not 0 <= value <= 600 for value in values)
        or values != sorted(values)
    ):
        raise ValueError("Arrival offsets must be bounded ordered integer seconds")
    return tuple(values)


def validate_plan(data):
    if not isinstance(data, dict) or set(data) != {
        "order_offsets_seconds",
        "independent_support_offsets_seconds",
        "deadline_seconds",
    }:
        raise ValueError("Only synthetic arrival offsets and deadline are accepted")
    orders = offsets(data["order_offsets_seconds"], required=True)
    support = offsets(data["independent_support_offsets_seconds"], required=False)
    deadline = data["deadline_seconds"]
    if (
        type(deadline) is not int
        or not 120 <= deadline <= 900
        or max((*orders, *support)) + 120 > deadline
    ):
        raise ValueError("Arrival plan requires bounded drainage time")
    return orders, support, deadline


def compile_histogram(data):
    """Expand bounded aggregate bins into synthetic offsets, never actual arrival times."""
    required = {"scope", "bin_seconds", "placement", "bins", "deadline_seconds"}
    if (
        not isinstance(data, dict)
        or not required <= set(data) <= required | {"minimum_reportable_cases"}
        or data["scope"] not in ("synthetic", "operator_supplied")
        or type(data["bin_seconds"]) is not int
        or not 1 <= data["bin_seconds"] <= 60
        or data["placement"] not in ("burst", "spread")
        or not isinstance(data["bins"], list)
        or not 1 <= len(data["bins"]) <= 601
    ):
        raise ValueError("Invalid aggregate arrival histogram")
    minimum = data.get("minimum_reportable_cases")
    if data["scope"] == "operator_supplied":
        if type(minimum) is not int or minimum < 2:
            raise ValueError("Require an approved reporting minimum")
    elif "minimum_reportable_cases" in data:
        raise ValueError("Synthetic bins do not require a reporting policy")
    width = data["bin_seconds"]
    result = {
        "order_offsets_seconds": [],
        "independent_support_offsets_seconds": [],
        "deadline_seconds": data["deadline_seconds"],
    }
    previous = -1
    for item in data["bins"]:
        if not isinstance(item, dict) or set(item) != {
            "start_seconds",
            "orders",
            "independent_support",
        }:
            raise ValueError("Only aggregate bin counts are accepted")
        start = item["start_seconds"]
        if type(start) is not int or not 0 <= start <= 600 or start % width or start <= previous:
            raise ValueError("Arrival bins must be unique and ordered")
        previous = start
        for field, output in (
            ("orders", "order_offsets_seconds"),
            ("independent_support", "independent_support_offsets_seconds"),
        ):
            size = item[field]
            if (
                type(size) is not int
                or not 0 <= size <= MAX_ARRIVALS - len(result[output])
                or (minimum is not None and 0 < size < minimum)
            ):
                raise ValueError("Arrival count exceeds bounds or reporting minimum")
            result[output].extend(
                start + (index * width // size if data["placement"] == "spread" else 0)
                for index in range(size)
            )
    return validate_plan(result)


def parse_plan(raw):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Arrival plan must be bounded UTF-8 JSON") from None


def load_plan(path):
    data = read_scoped_json(path, MAX_BYTES, parse_plan)
    if isinstance(data, dict) and "bins" in data:
        return compile_histogram(data)
    return validate_plan(data)


def checked_timings(values):
    """Reject nonfinite or backwards-clock latency observations."""
    samples = list(values)
    if not samples or any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
        for value in samples
    ):
        raise ValueError("Invalid measured workload latency")
    return samples


def arrival_summary(planned, actual, *, require_ordered=True, maximum_start_delay=None):
    """Compare synthetic scheduled offsets with observed request-start offsets."""
    if maximum_start_delay is not None and (
        not checked_timings([maximum_start_delay]) or not 0 < maximum_start_delay <= 900
    ):
        raise ValueError("Invalid supplied arrival fidelity bound")
    if len(planned) != len(actual):
        raise ValueError("Incomplete arrival timing evidence")
    if not planned:
        return None
    expected, observed = checked_timings(planned), checked_timings(actual)
    if expected != sorted(expected) or (require_ordered and observed != sorted(observed)):
        raise ValueError("Arrival timing evidence is not ordered")
    delay = checked_timings(
        observed_time - expected_time
        for expected_time, observed_time in zip(expected, observed, strict=True)
    )
    return {
        "samples": len(delay),
        "planned_first_seconds": expected[0],
        "planned_last_seconds": expected[-1],
        "observed_first_seconds": round(min(observed), 3),
        "observed_last_seconds": round(max(observed), 3),
        "start_delay_p95_seconds": percentile_ms(delay, 0.95),
        "start_delay_max_seconds": round(max(delay), 3),
        **(
            {
                "supplied_maximum_start_delay_seconds": maximum_start_delay,
                "within_supplied_start_delay": max(delay) <= maximum_start_delay,
            }
            if maximum_start_delay is not None
            else {}
        ),
    }
