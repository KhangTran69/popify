"""Synthetic evidence consistency and tamper tests, never operational acceptance."""

import json
import zipfile

import pytest

from scripts.collect_webhook_timing import LABELS
from scripts.workload_evidence import (
    FILES,
    LEGACY_LABELS,
    MANIFEST,
    PRE_REPLAY_SPLIT_LABELS,
    PROFILES,
    SCOPE,
    make_manifest,
    verify_archive,
    verify_suite,
)

REVISION = "a" * 40
RUN = "123"


def raw_files(profile):
    count, independent, _, _, _ = PROFILES[profile]
    custom = profile.endswith("bursty")
    dispatch = profile == "sustained-dispatch"
    expected = "custom" if custom else "sustained" if dispatch else profile
    parallel = {"concurrent-bursty": 4, "duplicate-bursty": 2}.get(profile, 1)
    order_interval, support_interval = {
        "custom": (None, None),
        "steady": (25, None),
        "overload": (10, None),
        "mixed": (15, 8),
        "sustained": (20, 15),
    }[expected]

    def queue(samples):
        return {"samples": samples, "p50_seconds": 20, "p95_seconds": 30, "max_seconds": 40}

    workload = {
        "profile": expected,
        "scope": SCOPE,
        "dispatch_enabled": dispatch,
        "orders": count,
        "support_cases": count + independent,
        "independent_support_cases": independent,
        "configured_arrival_parallelism": parallel,
        "simultaneous_duplicate_requests": profile == "duplicate-bursty",
        "elapsed_seconds": 200,
        "deadline_seconds": 540,
        "arrival_interval_seconds": order_interval,
        "independent_support_interval_seconds": support_interval,
        "order_offsets_seconds": [0, 0, 0, 60, 60, 60, 120, 120, 120, 180, 180, 180],
        "independent_support_offsets_seconds": [5, 5, 5, 65, 65, 65, 125, 125, 125, 185, 185, 185],
        "peak_concurrent_arrival_tasks": parallel,
        "duplicate_order_ack_ms": {"samples": count, "p95": 20}
        if profile == "duplicate-bursty"
        else None,
        "delayed_exception_pending": True,
        "final_backlog": {"orders": 0, "support": 0},
        "peak_observed_order_backlog": 4,
        "delivery_attempts": {"records": count, "retried": 0},
        "support_attempts": {"records": count + independent, "retried": 0},
        "dispatch_attempts": {key: {"succeeded": 2, "failed": 0} for key in ("orders", "support")}
        if dispatch
        else {},
        "worker_polls": {
            key: {
                "observed_polls": 3,
                "outcomes": {
                    outcome: expected_count,
                    "failed": 0,
                    "exhausted": 0,
                    "duplicate": 0,
                    "deferred": 0,
                },
            }
            for key, outcome, expected_count in (
                ("orders", "processed", count),
                ("support", "needs_review", count + independent),
            )
        },
        "network_ack_ms": {"p50": 10, "p95": 20},
        "support_ack_ms": {"p50": 10, "p95": 20},
        "order_queue": queue(count),
        "support_queue": queue(count + independent),
    }
    sample = {"ordinal": 1, "duration_ms": len(LABELS), "phases_ms": dict.fromkeys(LABELS, 1)}
    timing = {
        "status": "observed",
        "complete": True,
        "expected_receipts": count,
        "receipt_count": count,
        "invalid_count": 0,
        "first": sample,
        "slowest": sample,
        "phase_maxima": {label: {"ordinal": 1, "duration_ms": 1} for label in LABELS},
    }
    return {
        FILES[0]: ("SCHEDULED WORKLOAD " + json.dumps(workload)).encode(),
        FILES[1]: json.dumps(timing).encode(),
    }


def package(path, profile, attempt=1, mutate=None):
    raw = raw_files(profile)
    manifest = make_manifest(REVISION, RUN, attempt, profile, raw)
    if mutate:
        mutate(raw, manifest)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in raw.items():
            archive.writestr(name, content)
        archive.writestr(MANIFEST, json.dumps(manifest))
    return path


def test_full_suite_requires_all_profiles_and_selected_attempts(tmp_path):
    attempts = dict.fromkeys(PROFILES, 1)
    attempts["overload"] = 2
    paths = [
        package(tmp_path / (profile + ".zip"), profile, attempts[profile]) for profile in PROFILES
    ]
    result = verify_suite(paths, REVISION, RUN, attempts)
    assert result["total_valid_receipts"] == 126
    assert result["gate_decision"] == "not_evaluated"
    with pytest.raises(ValueError):
        verify_suite(paths, REVISION, RUN, dict.fromkeys(PROFILES, 1))
    with pytest.raises(ValueError):
        verify_suite(paths[:-1] + [paths[0]], REVISION, RUN, attempts)


def test_archive_rejects_substitution_and_wrong_revision(tmp_path):
    def mutate(raw, manifest):
        raw[FILES[1]] += b" "

    path = package(tmp_path / "tampered.zip", "steady", mutate=mutate)
    with pytest.raises(ValueError):
        verify_archive(path, REVISION, RUN, {"steady": 1})
    path = package(tmp_path / "valid.zip", "steady")
    with pytest.raises(ValueError):
        verify_archive(path, "b" * 40, RUN, {"steady": 1})


@pytest.mark.parametrize(
    "change",
    [
        {"network_ack_ms": {"p50": 10, "p95": 501}},
        {"orders": True},
        {"final_backlog": {"orders": 1, "support": 0}},
        {"dispatch_enabled": True},
    ],
)
def test_manifest_refuses_invalid_workload(change):
    raw = raw_files("steady")
    value = json.loads(raw[FILES[0]].decode().removeprefix("SCHEDULED WORKLOAD "))
    value.update(change)
    raw[FILES[0]] = ("SCHEDULED WORKLOAD " + json.dumps(value)).encode()
    with pytest.raises(ValueError):
        make_manifest(REVISION, RUN, 1, "steady", raw)


def test_manifest_refuses_incomplete_or_invalid_receipt_diagnostics():
    raw = raw_files("steady")
    timing = json.loads(raw[FILES[1]])
    timing["first"]["phases_ms"][LABELS[0]] = 999
    raw[FILES[1]] = json.dumps(timing).encode()
    with pytest.raises(ValueError):
        make_manifest(REVISION, RUN, 1, "steady", raw)


def test_zip_rejects_unexpected_members_without_extracting(tmp_path):
    path = package(tmp_path / "extra.zip", "steady")
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("../unexpected", "fixture")
    with pytest.raises(ValueError):
        verify_archive(path, REVISION, RUN, {"steady": 1})


def test_manifest_rejects_boolean_run_attempt(tmp_path):
    def mutate(raw, manifest):
        manifest["run_attempt"] = True

    path = package(tmp_path / "invalid-attempt.zip", "steady", mutate=mutate)
    with pytest.raises(ValueError):
        verify_archive(path, REVISION, RUN, {"steady": 1})


def test_historical_phase_schema_remains_verifiable():
    raw = raw_files("steady")
    timing = json.loads(raw[FILES[1]])
    timing.pop("phase_maxima")
    for key in ("first", "slowest"):
        timing[key]["phases_ms"] = dict.fromkeys(LEGACY_LABELS, 1)
        timing[key]["duration_ms"] = len(LEGACY_LABELS)
    raw[FILES[1]] = json.dumps(timing).encode()
    assert make_manifest(REVISION, RUN, 1, "steady", raw)["version"] == 1


@pytest.mark.parametrize("damage", ["missing", "underreported", "invalid_ordinal", "mixed_schema"])
def test_manifest_rejects_invalid_refined_phase_maxima(damage):
    raw = raw_files("steady")
    timing = json.loads(raw[FILES[1]])
    if damage == "missing":
        timing.pop("phase_maxima")
    elif damage == "underreported":
        timing["phase_maxima"][LABELS[0]]["duration_ms"] = 0
    elif damage == "invalid_ordinal":
        timing["phase_maxima"][LABELS[0]]["ordinal"] = 13
    else:
        timing["slowest"]["phases_ms"] = dict.fromkeys(LEGACY_LABELS, 1)
        timing["slowest"]["duration_ms"] = len(LEGACY_LABELS)
    raw[FILES[1]] = json.dumps(timing).encode()
    with pytest.raises(ValueError):
        make_manifest(REVISION, RUN, 1, "steady", raw)


@pytest.mark.parametrize("outcome", ["processed", "failed", "exhausted", "duplicate", "deferred"])
def test_current_manifest_rejects_inconsistent_worker_outcomes(outcome):
    raw = raw_files("steady")
    value = json.loads(raw[FILES[0]].decode().removeprefix("SCHEDULED WORKLOAD "))
    value["worker_polls"]["orders"]["outcomes"][outcome] = 1
    raw[FILES[0]] = ("SCHEDULED WORKLOAD " + json.dumps(value)).encode()
    with pytest.raises(ValueError):
        make_manifest(REVISION, RUN, 1, "steady", raw)


def test_prior_refined_phase_schema_preserves_independent_verification():
    raw = raw_files("steady")
    timing = json.loads(raw[FILES[1]])
    for key in ("first", "slowest"):
        timing[key]["phases_ms"] = dict.fromkeys(PRE_REPLAY_SPLIT_LABELS, 1)
        timing[key]["duration_ms"] = len(PRE_REPLAY_SPLIT_LABELS)
    timing["phase_maxima"] = {
        label: {"ordinal": 1, "duration_ms": 1} for label in PRE_REPLAY_SPLIT_LABELS
    }
    raw[FILES[1]] = json.dumps(timing).encode()
    assert make_manifest(REVISION, RUN, 1, "steady", raw)["version"] == 1
    timing["phase_maxima"].pop("body_replay_and_routing")
    raw[FILES[1]] = json.dumps(timing).encode()
    with pytest.raises(ValueError):
        make_manifest(REVISION, RUN, 1, "steady", raw)
