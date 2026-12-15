"""Separate timing-blind rubric assessment of an independently selected pilot export.

No customer identifiers, timings, notes, original error labels or network access.
The supplied review cannot attest reviewer independence or merchant participation.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

from scripts.archive_custody import private_dir, require_same_directory
from scripts.archive_lifecycle import custody_lock
from scripts.local_evidence import read_private_bytes
from scripts.pilot_capture import PHASES, publish
from scripts.pilot_provenance import (
    MAX_PLAN_BYTES,
    MAX_SEAL_BYTES,
    canonical,
    export_digest,
    plan_for,
    valid_binding,
    verify_export,
)
from scripts.pilot_value import (
    MAX_CASES_PER_COHORT,
    MAX_INPUT_BYTES,
    WORK_STRATA,
    parse_evidence,
)


def selected_seal(path):
    value = parse_evidence(read_private_bytes(path, MAX_SEAL_BYTES))
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "sha256"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not valid_binding(value["sha256"])
    ):
        raise ValueError("Invalid selected export seal")
    return value["sha256"]


def review_packet(plan, source_digest):
    if (
        not isinstance(plan, dict)
        or plan.get("version") != 2
        or not valid_binding(plan.get("capture_binding"))
        or not valid_binding(plan.get("protocol_digest"))
        or not valid_binding(source_digest)
        or plan.get("scope") not in ("synthetic", "operator_supplied")
        or not isinstance(plan.get("cohorts"), dict)
        or not plan["cohorts"]
        or not set(plan["cohorts"]) <= WORK_STRATA
    ):
        raise ValueError("Review requires a selected, protocol-bound preregistration")
    cohorts = {}
    for category, pair in plan["cohorts"].items():
        if not isinstance(pair, dict) or set(pair) != set(PHASES):
            raise ValueError("Invalid preregistered review cohorts")
        cohorts[category] = {}
        for phase, cohort in pair.items():
            if not isinstance(cohort, dict) or set(cohort) != {
                "measurement_revision",
                "error_rubric_revision",
                "case_count",
            }:
                raise ValueError("Invalid preregistered rubric")
            count = cohort["case_count"]
            if type(count) is not int or not 1 <= count <= MAX_CASES_PER_COHORT:
                raise ValueError("Invalid preregistered review count")
            cohorts[category][phase] = [None] * count
    return {
        "version": 1,
        "plan_sha256": hashlib.sha256(canonical(plan)).hexdigest(),
        "source_sha256": source_digest,
        "assessments": cohorts,
    }


def load_selected(plan_file, source_seal):
    plan = parse_evidence(read_private_bytes(plan_file, MAX_PLAN_BYTES))
    return review_packet(plan, selected_seal(source_seal))


def validate_review(value, expected):
    if (
        not isinstance(value, dict)
        or set(value) != set(expected)
        or type(value["version"]) is not int
        or value["version"] != 1
        or any(value[key] != expected[key] for key in ("plan_sha256", "source_sha256"))
        or not isinstance(value["assessments"], dict)
        or set(value["assessments"]) != set(expected["assessments"])
    ):
        raise ValueError("Review differs from the independently selected plan or source")
    for category, pair in expected["assessments"].items():
        actual = value["assessments"][category]
        if not isinstance(actual, dict) or set(actual) != set(pair):
            raise ValueError("Review omitted or substituted a cohort")
        for phase, slots in pair.items():
            labels = actual[phase]
            if (
                not isinstance(labels, list)
                or len(labels) != len(slots)
                or any(label is not None and type(label) is not bool for label in labels)
            ):
                raise ValueError("Review omitted a case or supplied an invalid assessment")
    return value


def read_review(path, expected):
    raw = read_private_bytes(path, MAX_INPUT_BYTES)
    return raw, validate_review(parse_evidence(raw), expected)


def prepare(directory, plan_file, source_seal):
    root = Path(directory)
    with custody_lock(root):
        publish(root / "review.json", load_selected(plan_file, source_seal))


def assess(directory, plan_file, source_seal, category, phase, slot, error):
    root = Path(directory)
    if type(slot) is not int or slot < 1 or type(error) is not bool:
        raise ValueError("Use an explicit one-based slot and binary rubric assessment")
    with custody_lock(root):
        expected = load_selected(plan_file, source_seal)
        path = root / "review.json"
        raw, value = read_review(path, expected)
        if category not in value["assessments"] or phase not in PHASES:
            raise ValueError("Review cohort was not preregistered")
        labels = value["assessments"][category][phase]
        if slot > len(labels) or labels[slot - 1] is not None:
            raise ValueError("Review slot is absent or already assessed")
        labels[slot - 1] = error
        # Preserve the independent selection and private source while replacing.
        if load_selected(plan_file, source_seal) != expected:
            raise ValueError("Selected review inputs changed")
        if read_private_bytes(path, MAX_INPUT_BYTES) != raw:
            raise ValueError("Review changed during assessment")
        publish(path, value, replace=True)


def seal(directory, plan_file, source_seal, output):
    root, output = Path(directory), Path(output)
    parent = private_dir(output.parent)
    source_directory = private_dir(root)
    if root.resolve() == output.parent.resolve():
        raise ValueError("Keep the selected review seal in a separate private directory")
    with custody_lock(root):
        expected = load_selected(plan_file, source_seal)
        path = root / "review.json"
        raw, value = read_review(path, expected)
        if any(
            label is None
            for pair in value["assessments"].values()
            for labels in pair.values()
            for label in labels
        ):
            raise ValueError("Finalize all preregistered rubric assessments before sealing")
        require_same_directory(root, source_directory)
        if load_selected(plan_file, source_seal) != expected:
            raise ValueError("Selected review inputs changed during sealing")
        if read_private_bytes(path, MAX_INPUT_BYTES) != raw:
            raise ValueError("Review changed during sealing")
        require_same_directory(output.parent, parent)
        publish(output, {"version": 1, "sha256": export_digest(raw)})
        require_same_directory(output.parent, parent)


def compare_review(evidence, source_raw, review_file, review_seal, report):
    """Check selected review bytes against original observations without rewriting either."""
    expected = review_packet(plan_for(evidence), export_digest(source_raw))
    raw, value = read_review(review_file, expected)
    verify_export(raw, review_seal, parse_evidence)
    if evidence["scope"] == "operator_supplied" and (
        report["comparison"]["status"] == "privacy_suppressed"
        or any(report[phase].get("error_metrics_suppressed") for phase in PHASES)
    ):
        status = "privacy_suppressed"
    else:
        incomplete = different = False
        for category, pair in evidence["sessions"].items():
            for phase, cohort in pair.items():
                labels = value["assessments"][category][phase]
                for original, supplied in zip(cohort["cases"], labels, strict=True):
                    incomplete = incomplete or original["error"] is None or supplied is None
                    different = different or (
                        original["error"] is not None
                        and supplied is not None
                        and original["error"] != supplied
                    )
        status = "disagreement" if different else "incomplete" if incomplete else "matched"
    return {
        "status": status,
        "review_binding_status": "matched",
        "reviewer_independence_verified": False,
        "gate_decision": "not_evaluated",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--expected-plan-file", type=Path, required=True)
    parser.add_argument("--expected-export-digest-file", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    record = commands.add_parser("assess")
    record.add_argument("category", choices=sorted(WORK_STRATA))
    record.add_argument("phase", choices=PHASES)
    record.add_argument("slot", type=int)
    record.add_argument("outcome", choices=("ok", "error"))
    finish = commands.add_parser("seal")
    finish.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    inputs = (args.directory, args.expected_plan_file, args.expected_export_digest_file)
    try:
        if args.command == "prepare":
            prepare(*inputs)
        elif args.command == "assess":
            assess(*inputs, args.category, args.phase, args.slot, args.outcome == "error")
        else:
            seal(*inputs, args.output)
    except (OSError, ValueError):
        print("Review not saved; inspect the private selected evidence.", file=sys.stderr)
        return 2
    print(json.dumps({"status": "saved", "gate_decision": "not_evaluated"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
