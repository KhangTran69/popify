"""Compare anonymized, explicitly supplied active handling-time and error cohorts.

This offline calculator neither collects merchant data nor determines whether
a merchant pilot or commercialization gate is approved.
"""

import argparse
import json
import math
import sys
from pathlib import Path

from scripts.local_evidence import read_scoped_json

MAX_INPUT_BYTES = 1_000_000
COHORT_KEYS = {
    "total_cases",
    "active_handling_seconds",
    "cases_assessed_for_errors",
    "cases_with_errors",
}


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Measurements and targets must be numbers.")
    try:
        result = float(value)
    except OverflowError:
        raise ValueError("Measurements must be finite.") from None
    if not math.isfinite(result):
        raise ValueError("Measurements must be finite.")
    return result


def count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Case counts must be nonnegative integers.")
    return value


def median(values):
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    # Avoid overflow and underflow for finite positive measurements.
    lower, upper = ordered[middle - 1], ordered[middle]
    return lower + (upper - lower) / 2


def summarize_cohort(value):
    if not isinstance(value, dict) or set(value) != COHORT_KEYS:
        raise ValueError("Cohorts must contain only the four documented aggregate fields.")
    total = count(value["total_cases"])
    assessed = count(value["cases_assessed_for_errors"])
    errors = count(value["cases_with_errors"])
    durations = value["active_handling_seconds"]
    if (
        not isinstance(durations, list)
        or len(durations) > total
        or errors > assessed
        or assessed > total
    ):
        raise ValueError("Cohort counts and measurement coverage are inconsistent.")
    measured = [number(item) for item in durations]
    if any(item <= 0 for item in measured):
        raise ValueError("Active handling durations must be positive.")
    return {
        "total_cases": total,
        "cases_with_measured_time": len(measured),
        "cases_missing_time": total - len(measured),
        "median_active_handling_seconds": median(measured),
        "cases_assessed_for_errors": assessed,
        "cases_missing_error_assessment": total - assessed,
        "cases_with_errors": errors,
        "error_rate_percent": 100 * (errors / assessed) if assessed else None,
        "complete": total > 0 and len(measured) == assessed == total,
    }


def suppress_small_cohort(cohort, minimum):
    """Suppress small operator-supplied cells before serializing a report."""
    if (
        min(
            cohort["total_cases"],
            cohort["cases_with_measured_time"],
            cohort["cases_assessed_for_errors"],
        )
        < minimum
    ):
        return {
            **dict.fromkeys(cohort),
            "complete": cohort["complete"],
            "privacy_suppressed": True,
            "error_metrics_suppressed": True,
        }
    # A small unmeasured or unassessed remainder is also a disclosure cell.
    # Suppress the entire cohort rather than exposing it through subtraction.
    if any(
        0 < cohort[name] < minimum
        for name in ("cases_missing_time", "cases_missing_error_assessment")
    ):
        return {
            **dict.fromkeys(cohort),
            "complete": cohort["complete"],
            "privacy_suppressed": True,
            "error_metrics_suppressed": True,
        }
    result = {**cohort, "privacy_suppressed": False, "error_metrics_suppressed": False}
    errors = cohort["cases_with_errors"]
    assessed = cohort["cases_assessed_for_errors"]
    # Suppress both cells of a small binary outcome; a rate would disclose the count.
    if min(errors, assessed - errors) < minimum:
        result.update(
            cases_with_errors=None,
            error_rate_percent=None,
            error_metrics_suppressed=True,
        )
    return result


WORK_STRATA = frozenset(
    ("order_review", "order_status", "damaged_item", "refund", "cancellation", "other")
)


def summarize_stratified(value):
    """Compare pooled medians only after checking supplied disjoint work cohorts."""
    required = {"scope", "strata"}
    allowed = required | {"target_percent", "minimum_reportable_cases"}
    if not required <= set(value) <= allowed:
        raise ValueError("Invalid stratified evidence fields")
    strata = value["strata"]
    if not isinstance(strata, dict) or not strata or not set(strata) <= WORK_STRATA:
        raise ValueError("Require fixed, identifier-free work categories")
    pooled = {
        phase: {
            "total_cases": 0,
            "active_handling_seconds": [],
            "cases_assessed_for_errors": 0,
            "cases_with_errors": 0,
        }
        for phase in ("baseline", "observed")
    }
    pairs = []
    complete = True
    sparse = False
    minimum = (
        count(value.get("minimum_reportable_cases"))
        if value["scope"] == "operator_supplied"
        else None
    )
    for pair in strata.values():
        if not isinstance(pair, dict) or set(pair) != {"baseline", "observed"}:
            raise ValueError("Each category requires both cohorts")
        for phase, cohort in pair.items():
            summary = summarize_cohort(cohort)
            complete = complete and summary["complete"]
            if minimum is not None:
                sparse = sparse or suppress_small_cohort(summary, minimum)["privacy_suppressed"]
            for field in COHORT_KEYS:
                pooled[phase][field] += cohort[field]
        pairs.append((pair["baseline"]["total_cases"], pair["observed"]["total_cases"]))
    report = summarize(
        {
            **{key: item for key, item in value.items() if key != "strata"},
            **pooled,
        }
    )
    baseline_total = pooled["baseline"]["total_cases"]
    observed_total = pooled["observed"]["total_cases"]
    same_mix = all(before * observed_total == after * baseline_total for before, after in pairs)
    status = (
        "privacy_suppressed"
        if sparse
        else "incomplete"
        if not complete
        else "matched"
        if same_mix
        else "different"
    )
    report["comparison_basis"] = "supplied_disjoint_work_strata"
    report["work_mix_status"] = status
    if status != "matched":
        report["comparison"].update(
            status="privacy_suppressed" if sparse else "noncomparable_work_mix",
            median_active_handling_time_reduction_percent=None,
            error_rate_change_percentage_points=None,
            meets_supplied_target=None,
        )
    if sparse:
        for phase in ("baseline", "observed"):
            report[phase] = {
                **dict.fromkeys(report[phase]),
                "privacy_suppressed": True,
                "error_metrics_suppressed": True,
            }
    report["interpretation"] = (
        "Descriptive pooled comparison of supplied disjoint cohorts with exact matching "
        "category proportions. Actual category assignment, measurement method, overlap, "
        "authorization and representativeness require separate review."
    )
    return report


def summarize(value):
    if isinstance(value, dict) and "strata" in value:
        return summarize_stratified(value)
    required = {"scope", "baseline", "observed"}
    allowed = required | {"target_percent", "minimum_reportable_cases"}
    if not isinstance(value, dict) or not required <= set(value) <= allowed:
        raise ValueError("Use only the documented evidence fields; identifiers are not accepted.")
    if value["scope"] not in ("synthetic", "operator_supplied"):
        raise ValueError("Evidence scope must be synthetic or operator_supplied.")
    minimum = None
    if value["scope"] == "operator_supplied":
        if "minimum_reportable_cases" not in value:
            raise ValueError("Operator-supplied evidence requires an approved reporting minimum.")
        minimum = count(value["minimum_reportable_cases"])
        if minimum < 2:
            raise ValueError("The reporting minimum must be at least two cases.")
    elif "minimum_reportable_cases" in value:
        raise ValueError("The reporting minimum applies only to operator-supplied evidence.")
    target = number(value["target_percent"]) if "target_percent" in value else None
    if target is not None and not 0 <= target <= 100:
        raise ValueError("The supplied improvement target must be between 0 and 100 percent.")
    baseline = summarize_cohort(value["baseline"])
    observed = summarize_cohort(value["observed"])
    complete = baseline["complete"] and observed["complete"]
    if minimum is not None:
        baseline = suppress_small_cohort(baseline, minimum)
        observed = suppress_small_cohort(observed, minimum)
    suppressed = baseline.get("privacy_suppressed") or observed.get("privacy_suppressed")
    reduction = error_change = meets_target = None
    if complete and not suppressed:
        baseline_median = baseline["median_active_handling_seconds"]
        observed_median = observed["median_active_handling_seconds"]
        reduction = 100 * (1 - observed_median / baseline_median)
        if not math.isfinite(reduction):
            raise ValueError("The relative comparison is outside the finite measurement range.")
        if (
            baseline["error_rate_percent"] is not None
            and observed["error_rate_percent"] is not None
        ):
            error_change = observed["error_rate_percent"] - baseline["error_rate_percent"]
        if target is not None:
            meets_target = reduction >= target
    return {
        "scope": value["scope"],
        "baseline": baseline,
        "observed": observed,
        "comparison": {
            "status": (
                "privacy_suppressed"
                if suppressed
                else "complete"
                if complete
                else "insufficient_evidence"
            ),
            "median_active_handling_time_reduction_percent": reduction,
            "error_rate_change_percentage_points": error_change,
            "supplied_target_percent": target,
            "meets_supplied_target": meets_target,
        },
        **({"minimum_reportable_cases": minimum} if minimum is not None else {}),
        "gate_decision": "not_evaluated",
        "interpretation": (
            "Descriptive comparison only; scope, representativeness, active-time method, "
            "error rubric, authorization and commercial value require separate review."
        ),
    }


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate evidence fields are not accepted.")
        result[key] = value
    return result


def parse_evidence(raw):
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Evidence exceeds the local input size limit.")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Evidence must be a bounded UTF-8 JSON document.") from None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Local anonymized aggregate JSON file")
    parser.add_argument("--require-comparable-mix", action="store_true")
    args = parser.parse_args(argv)
    try:
        evidence = read_scoped_json(args.input, MAX_INPUT_BYTES, parse_evidence)
        if args.require_comparable_mix and (
            not isinstance(evidence, dict) or "strata" not in evidence
        ):
            raise ValueError("Comparable work strata are required")
        report = summarize(evidence)
        encoded = json.dumps(report, allow_nan=False, indent=2, sort_keys=True)
    except OSError:
        print("Could not read the evidence file.", file=sys.stderr)
        return 2
    except ValueError:
        # Never echo unknown fields, raw measurements, file contents, or identifiers.
        print(
            "Invalid or incomplete evidence structure; review the documented input contract.",
            file=sys.stderr,
        )
        return 2
    print(encoded)
    return 2 if args.require_comparable_mix and report["work_mix_status"] != "matched" else 0


if __name__ == "__main__":
    raise SystemExit(main())
