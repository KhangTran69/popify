"""Bind and independently check the eight fixed synthetic workload reports.

No GitHub credentials, application connection, extraction, or release decision.
The selected revision/run must come from an independently reviewed CI record.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from scripts.collect_webhook_timing import LABELS, number

# order count, independent support count, deadline, order/support p95 limits.
PROFILES = {
    "steady": (12, 0, 540, 120, 120),
    "overload": (18, 0, 540, 180, None),
    "mixed": (12, 24, 660, None, 180),
    "sustained": (24, 36, 900, 120, 120),
    "sustained-dispatch": (24, 36, 900, 120, 120),
    "bursty": (12, 12, 540, 120, 120),
    "concurrent-bursty": (12, 12, 540, 120, 120),
    "duplicate-bursty": (12, 12, 540, 120, 120),
}
# Preserve historical evidence without relabeling its coarser observations.
LEGACY_LABELS = (
    "admission_and_body",
    "dependency_and_worker_wait",
    "signature_and_validation",
    "connection_and_replay_lookup",
    "delivery_insert",
    "audit_and_commit",
    "response_headers",
)
# Prior 13-phase records retain their original meaning and maxima.
PRE_REPLAY_SPLIT_LABELS = (
    "middleware_entry",
    "admission",
    "body_receive_and_buffer",
    "body_replay_and_routing",
    "dependency_and_worker_wait",
    "signature_and_validation",
    "db_checkout_and_lock_policy",
    "delivery_lookup",
    "event_replay_check",
    "delivery_insert",
    "audit_staging",
    "database_commit",
    "response_headers",
)
PRE_AUDIT_FLUSH_LABELS = tuple(label for label in LABELS if label != "audit_flush")
FILES = ("scheduled-workload.log", "webhook-timing.json")
MANIFEST = "workload-evidence.json"
MAX_BYTES = 1_000_000
SCOPE = "Synthetic items, actual HTTP and n8n; not merchant capacity or SLA"


def require(condition):
    if not condition:
        raise ValueError("Workload evidence does not satisfy the selected contract")


def exact_count(value, expected):
    return type(value) is int and value == expected


def positive_int(value):
    return type(value) is int and value > 0


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def decode(raw):
    require(0 < len(raw) <= MAX_BYTES)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def parse_workload(raw):
    require(0 < len(raw) <= MAX_BYTES)
    prefix = "SCHEDULED WORKLOAD "
    rows = [
        line[len(prefix) :] for line in raw.decode("utf-8").splitlines() if line.startswith(prefix)
    ]
    require(len(rows) == 1)
    return decode(rows[0].encode("utf-8"))


def check_statistic(value, *, limit=None, count=None):
    require(isinstance(value, dict))
    key = "p95" if count is None else "p95_seconds"
    p95 = value[key]
    require(number(p95) and (limit is None or p95 <= limit))
    if count is not None:
        require(exact_count(value["samples"], count))
        require(number(value["max_seconds"]) and p95 <= value["max_seconds"])
        median = value["p50_seconds"]
    else:
        median = value["p50"]
    require(number(median) and median <= p95)
    return p95


def check_sample(sample, count, *, first=False, labels=LABELS):
    require(isinstance(sample, dict) and set(sample) == {"ordinal", "duration_ms", "phases_ms"})
    require(positive_int(sample["ordinal"]) and sample["ordinal"] <= count)
    require(not first or sample["ordinal"] == 1)
    duration = sample["duration_ms"]
    phases = sample["phases_ms"]
    require(number(duration) and isinstance(phases, dict) and set(phases) == set(labels))
    require(all(number(value) for value in phases.values()))
    require(abs(sum(phases.values()) - duration) <= 1)
    return duration


def check_worker_outcomes(workload, count, independent):
    polls = workload["worker_polls"]
    require(isinstance(polls, dict) and set(polls) == {"orders", "support"})
    for key, outcome, expected in (
        ("orders", "processed", count),
        ("support", "needs_review", count + independent),
    ):
        entry = polls[key]
        require(positive_int(entry["observed_polls"]))
        outcomes = entry["outcomes"]
        require(exact_count(outcomes[outcome], expected))
        for failure in ("failed", "exhausted", "duplicate", "deferred"):
            require(exact_count(outcomes[failure], 0))


def check_reports(profile, raw_files):
    count, independent, deadline, order_limit, support_limit = PROFILES[profile]
    workload = parse_workload(raw_files[FILES[0]])
    timing = decode(raw_files[FILES[1]])
    custom = profile.endswith("bursty")
    dispatch = profile == "sustained-dispatch"
    expected_profile = "custom" if custom else "sustained" if dispatch else profile
    parallelism = {"concurrent-bursty": 4, "duplicate-bursty": 2}.get(profile, 1)
    require(workload["profile"] == expected_profile and workload["scope"] == SCOPE)
    require(workload["dispatch_enabled"] is dispatch)
    require(exact_count(workload["orders"], count))
    require(exact_count(workload["support_cases"], count + independent))
    require(exact_count(workload["independent_support_cases"], independent))
    require(exact_count(workload["configured_arrival_parallelism"], parallelism))
    require(workload["simultaneous_duplicate_requests"] is (profile == "duplicate-bursty"))
    require(number(workload["elapsed_seconds"]) and 0 < workload["elapsed_seconds"] <= deadline)
    if custom:
        require(exact_count(workload["deadline_seconds"], deadline))
        require(
            workload["order_offsets_seconds"] == [0, 0, 0, 60, 60, 60, 120, 120, 120, 180, 180, 180]
        )
        require(
            workload["independent_support_offsets_seconds"]
            == [5, 5, 5, 65, 65, 65, 125, 125, 125, 185, 185, 185]
        )
    else:
        order_interval, support_interval = {
            "steady": (25, None),
            "overload": (10, None),
            "mixed": (15, 8),
            "sustained": (20, 15),
        }[expected_profile]
        require(exact_count(workload["arrival_interval_seconds"], order_interval))
        require(workload["independent_support_interval_seconds"] == support_interval)
    if parallelism > 1:
        require(positive_int(workload["peak_concurrent_arrival_tasks"]))
        require(1 < workload["peak_concurrent_arrival_tasks"] <= parallelism)
    if profile == "duplicate-bursty":
        duplicate = workload["duplicate_order_ack_ms"]
        require(exact_count(duplicate["samples"], count) and number(duplicate["p95"]))
    else:
        require(workload["duplicate_order_ack_ms"] is None)
    require(workload["delayed_exception_pending"] is True)
    backlog = workload["final_backlog"]
    require(set(backlog) == {"orders", "support"})
    require(all(exact_count(value, 0) for value in backlog.values()))
    if profile == "overload":
        require(positive_int(workload["peak_observed_order_backlog"]))
        require(workload["peak_observed_order_backlog"] > 3)
    for key, expected in (("delivery_attempts", count), ("support_attempts", count + independent)):
        attempts = workload[key]
        require(exact_count(attempts["records"], expected))
        require(exact_count(attempts["retried"], 0))
    dispatch_attempts = workload["dispatch_attempts"]
    if dispatch:
        require(set(dispatch_attempts) == {"orders", "support"})
        for attempts in dispatch_attempts.values():
            require(positive_int(attempts["succeeded"]))
            # Report failures rather than introducing a new dispatch SLA.
            require(type(attempts["failed"]) is int and attempts["failed"] >= 0)
    else:
        require(dispatch_attempts == {})
    ack = check_statistic(workload["network_ack_ms"], limit=500)
    check_statistic(workload["support_ack_ms"], limit=500)
    order = check_statistic(workload["order_queue"], limit=order_limit, count=count)
    support = check_statistic(
        workload["support_queue"], limit=support_limit, count=count + independent
    )
    require(timing["status"] == "observed" and timing["complete"] is True)
    require(exact_count(timing["receipt_count"], count))
    require(exact_count(timing["expected_receipts"], count))
    require(exact_count(timing["invalid_count"], 0))
    first_phases = timing["first"]["phases_ms"]
    require(isinstance(first_phases, dict))
    labels = next(
        (
            schema
            for schema in (LEGACY_LABELS, PRE_REPLAY_SPLIT_LABELS, PRE_AUDIT_FLUSH_LABELS, LABELS)
            if set(first_phases) == set(schema)
        ),
        None,
    )
    require(labels is not None)
    first = check_sample(timing["first"], count, first=True, labels=labels)
    slowest = check_sample(timing["slowest"], count, labels=labels)
    if labels == LEGACY_LABELS:
        require("phase_maxima" not in timing)
    else:
        check_worker_outcomes(workload, count, independent)
        maxima = timing.get("phase_maxima")
        require(isinstance(maxima, dict) and set(maxima) == set(labels))
        for label, peak in maxima.items():
            require(isinstance(peak, dict) and set(peak) == {"ordinal", "duration_ms"})
            require(positive_int(peak["ordinal"]) and peak["ordinal"] <= count)
            value = peak["duration_ms"]
            require(number(value) and value <= slowest + 1)
            for sample in (timing["first"], timing["slowest"]):
                observed = sample["phases_ms"][label]
                require(value >= observed)
                if peak["ordinal"] == sample["ordinal"]:
                    require(value == observed)
    require(first <= slowest)
    if timing["slowest"]["ordinal"] == 1:
        require(timing["slowest"] == timing["first"])
    return {
        "profile": profile,
        "receipts": count,
        "network_ack_p95_ms": ack,
        "order_queue_p95_seconds": order,
        "support_queue_p95_seconds": support,
        "first_server_ms": first,
        "slowest_server_ms": slowest,
        "dispatch_failures": sum(item["failed"] for item in dispatch_attempts.values()),
    }


def identity(revision, run_id, attempt, profile):
    require(isinstance(revision, str) and bool(re.fullmatch(r"[0-9a-f]{40}", revision)))
    require(isinstance(run_id, str) and bool(re.fullmatch(r"[1-9][0-9]{0,19}", run_id)))
    require(positive_int(attempt) and profile in PROFILES)
    return {"revision": revision, "run_id": run_id, "run_attempt": attempt, "profile": profile}


def make_manifest(revision, run_id, attempt, profile, raw_files):
    selected = identity(revision, run_id, attempt, profile)
    require(set(raw_files) == set(FILES))
    check_reports(profile, raw_files)
    return {"version": 1, **selected, "sha256": {key: digest(raw_files[key]) for key in FILES}}


def read_archive(path):
    require(path.stat().st_size <= 4 * MAX_BYTES)
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        require(len(entries) == 3 and {item.filename for item in entries} == {*FILES, MANIFEST})
        require(all(not item.is_dir() and 0 < item.file_size <= MAX_BYTES for item in entries))
        return {item.filename: archive.read(item) for item in entries}


def verify_archive(path, revision, run_id, expected_attempts):
    raw = read_archive(path)
    manifest = decode(raw.pop(MANIFEST))
    profile = manifest["profile"]
    require(profile in expected_attempts)
    expected = make_manifest(revision, run_id, expected_attempts[profile], profile, raw)
    require(type(manifest["version"]) is int and type(manifest["run_attempt"]) is int)
    require(manifest == expected)
    return check_reports(profile, raw)


def verify_suite(paths, revision, run_id, expected_attempts):
    require(len(paths) == len(PROFILES) and set(expected_attempts) == set(PROFILES))
    reports = {}
    for path in paths:
        report = verify_archive(path, revision, run_id, expected_attempts)
        require(report["profile"] not in reports)
        reports[report["profile"]] = report
    require(set(reports) == set(PROFILES))
    return {
        "scope": "synthetic repository evidence consistency only",
        "revision": revision,
        "run_id": run_id,
        "run_attempts": expected_attempts,
        "profiles": reports,
        "total_valid_receipts": sum(item["receipts"] for item in reports.values()),
        "gate_decision": "not_evaluated",
    }


def publish(profile):
    require(os.environ.get("GITHUB_ACTIONS") == "true")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    require(revision == os.environ.get("GITHUB_SHA"))
    raw_files = {}
    for name in FILES:
        with Path(name).open("rb") as source:
            raw_files[name] = source.read(MAX_BYTES + 1)
    manifest = make_manifest(
        revision,
        os.environ["GITHUB_RUN_ID"],
        int(os.environ["GITHUB_RUN_ATTEMPT"]),
        profile,
        raw_files,
    )
    with Path(MANIFEST).open("x") as output:
        json.dump(manifest, output, sort_keys=True, allow_nan=False)
        output.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("publish")
    create.add_argument("--profile", required=True, choices=sorted(PROFILES))
    verify = commands.add_parser("verify")
    verify.add_argument("--revision", required=True)
    verify.add_argument("--run-id", required=True)
    verify.add_argument("--run-attempt", required=True, type=int)
    verify.add_argument("--attempt", action="append", default=[], metavar="PROFILE=ATTEMPT")
    verify.add_argument("archives", type=Path, nargs=8)
    args = parser.parse_args(argv)
    try:
        if args.command == "publish":
            publish(args.profile)
            return 0
        require(positive_int(args.run_attempt))
        attempts = dict.fromkeys(PROFILES, args.run_attempt)
        overrides = set()
        for item in args.attempt:
            profile, separator, attempt = item.partition("=")
            require(bool(separator) and profile in PROFILES and profile not in overrides)
            require(attempt.isascii() and attempt.isdecimal() and len(attempt) <= 10)
            attempts[profile] = int(attempt)
            require(positive_int(attempts[profile]))
            overrides.add(profile)
        report = verify_suite(args.archives, args.revision, args.run_id, attempts)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        RuntimeError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
    ):
        print(
            "Workload evidence incomplete or inconsistent; inspect selected CI evidence.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
