import json

import pytest

from scripts.pilot_value import main, parse_evidence, summarize


def cohort(durations, *, total=4, assessed=4, errors=1):
    return {
        "total_cases": total,
        "active_handling_seconds": durations,
        "cases_assessed_for_errors": assessed,
        "cases_with_errors": errors,
    }


def synthetic():
    return {
        "scope": "synthetic",
        "baseline": cohort([80, 100, 100, 120]),
        "observed": cohort([60, 70, 80, 90], errors=0),
        "target_percent": 20,
    }


def test_complete_comparison_uses_active_time_and_explicit_error_denominator():
    report = summarize(synthetic())
    assert report["baseline"]["median_active_handling_seconds"] == 100
    assert report["observed"]["median_active_handling_seconds"] == 75
    comparison = report["comparison"]
    assert comparison["status"] == "complete"
    assert comparison["median_active_handling_time_reduction_percent"] == 25
    assert comparison["error_rate_change_percentage_points"] == -25
    assert comparison["meets_supplied_target"] is True
    assert report["gate_decision"] == "not_evaluated"
    assert report["scope"] == "synthetic"
    assert "active_handling_seconds" not in report["baseline"]


def test_incomplete_cohort_does_not_claim_improvement():
    evidence = synthetic()
    evidence["observed"] = cohort([60, 70, 80], assessed=2, errors=1)
    report = summarize(evidence)
    assert report["observed"]["cases_missing_time"] == 1
    assert report["observed"]["cases_missing_error_assessment"] == 2
    assert report["observed"]["error_rate_percent"] == 50
    comparison = report["comparison"]
    assert comparison["status"] == "insufficient_evidence"
    assert comparison["median_active_handling_time_reduction_percent"] is None
    assert comparison["error_rate_change_percentage_points"] is None
    assert comparison["meets_supplied_target"] is None


def test_empty_and_no_target_have_no_implied_gate_decision():
    evidence = synthetic()
    del evidence["target_percent"]
    report = summarize(evidence)
    assert report["comparison"]["meets_supplied_target"] is None
    evidence["observed"] = cohort([], total=0, assessed=0, errors=0)
    report = summarize(evidence)
    assert report["observed"]["median_active_handling_seconds"] is None
    assert report["observed"]["error_rate_percent"] is None
    assert report["comparison"]["status"] == "insufficient_evidence"


def test_worse_observed_results_are_not_reported_as_improvement():
    evidence = synthetic()
    evidence["observed"] = cohort([150, 150, 150, 150], errors=2)
    comparison = summarize(evidence)["comparison"]
    assert comparison["median_active_handling_time_reduction_percent"] == -50
    assert comparison["error_rate_change_percentage_points"] == 25
    assert comparison["meets_supplied_target"] is False


@pytest.mark.parametrize("duration", [True, 0, -1, "100", float("nan"), float("inf")])
def test_invalid_durations_are_refused(duration):
    evidence = synthetic()
    evidence["observed"]["active_handling_seconds"][0] = duration
    with pytest.raises(ValueError):
        summarize(evidence)


@pytest.mark.parametrize(
    "field,value",
    [
        ("total_cases", 2),
        ("total_cases", True),
        ("cases_assessed_for_errors", 5),
        ("cases_with_errors", 5),
        ("customer_email", "synthetic@example.test"),
    ],
)
def test_inconsistent_or_unrecognized_fields_are_refused(field, value):
    evidence = synthetic()
    evidence["observed"][field] = value
    with pytest.raises(ValueError):
        summarize(evidence)


def test_duplicate_fields_and_non_json_are_refused():
    with pytest.raises(ValueError, match="Duplicate"):
        parse_evidence(b'{"scope":"synthetic","scope":"operator_supplied"}')
    with pytest.raises(ValueError):
        parse_evidence(b"not JSON")


def test_cli_exports_aggregates_and_sanitizes_invalid_input(tmp_path, capsys):
    source = tmp_path / "evidence.json"
    source.write_text(json.dumps(synthetic()), encoding="utf-8")
    assert main([str(source)]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["scope"] == "synthetic"
    evidence = synthetic()
    evidence["observed"]["unexpected"] = "sensitive-example-value"
    source.write_text(json.dumps(evidence), encoding="utf-8")
    assert main([str(source)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "sensitive-example-value" not in captured.err


def test_smallest_positive_measurements_do_not_underflow_to_zero():
    evidence = synthetic()
    evidence["baseline"] = cohort([5e-324] * 4)
    evidence["observed"] = cohort([5e-324] * 4)
    report = summarize(evidence)
    assert report["baseline"]["median_active_handling_seconds"] > 0
    assert report["comparison"]["median_active_handling_time_reduction_percent"] == 0


def operator_evidence():
    evidence = synthetic()
    evidence.update(scope="operator_supplied", minimum_reportable_cases=2)
    return evidence


@pytest.mark.parametrize("minimum", [None, True, 0, 1, 2.5, "2"])
def test_operator_evidence_requires_explicit_valid_reporting_floor(minimum):
    evidence = operator_evidence()
    if minimum is None:
        del evidence["minimum_reportable_cases"]
    else:
        evidence["minimum_reportable_cases"] = minimum
    with pytest.raises(ValueError):
        summarize(evidence)


def test_single_case_is_not_disclosed_by_median_counts_or_comparison():
    evidence = operator_evidence()
    evidence["observed"] = cohort([73.123], total=1, assessed=1, errors=1)
    report = summarize(evidence)
    assert report["observed"]["privacy_suppressed"] is True
    assert report["observed"]["total_cases"] is None
    assert report["observed"]["median_active_handling_seconds"] is None
    assert report["observed"]["cases_with_errors"] is None
    assert "73.123" not in json.dumps(report)
    assert report["comparison"]["status"] == "privacy_suppressed"
    assert report["comparison"]["median_active_handling_time_reduction_percent"] is None
    assert report["comparison"]["meets_supplied_target"] is None


def test_sparse_measurements_in_larger_cohort_are_suppressed():
    evidence = operator_evidence()
    evidence["observed"] = cohort([77], total=4, assessed=4, errors=2)
    report = summarize(evidence)
    assert report["observed"]["privacy_suppressed"] is True
    assert report["observed"]["median_active_handling_seconds"] is None
    assert report["comparison"]["status"] == "privacy_suppressed"


@pytest.mark.parametrize("errors", [0, 1, 3, 4])
def test_small_binary_outcome_cells_do_not_leak_via_rate_or_difference(errors):
    evidence = operator_evidence()
    evidence["baseline"]["cases_with_errors"] = 2
    evidence["observed"]["cases_with_errors"] = errors
    report = summarize(evidence)
    assert report["observed"]["error_metrics_suppressed"] is True
    assert report["observed"]["cases_with_errors"] is None
    assert report["observed"]["error_rate_percent"] is None
    assert report["comparison"]["error_rate_change_percentage_points"] is None
    assert report["comparison"]["median_active_handling_time_reduction_percent"] == 25


def test_reportable_cohorts_keep_descriptive_comparison_and_no_gate_decision():
    evidence = operator_evidence()
    evidence["baseline"]["cases_with_errors"] = 2
    evidence["observed"]["cases_with_errors"] = 2
    report = summarize(evidence)
    assert report["minimum_reportable_cases"] == 2
    assert report["observed"]["privacy_suppressed"] is False
    assert report["observed"]["error_metrics_suppressed"] is False
    assert report["comparison"]["error_rate_change_percentage_points"] == 0
    assert report["comparison"]["meets_supplied_target"] is True
    assert report["gate_decision"] == "not_evaluated"


def test_reporting_floor_cannot_be_misrepresented_as_synthetic_policy():
    evidence = synthetic()
    evidence["minimum_reportable_cases"] = 2
    with pytest.raises(ValueError):
        summarize(evidence)


@pytest.mark.parametrize("measured,assessed", [(3, 4), (4, 3), (3, 3)])
def test_small_missing_coverage_cells_cannot_be_reconstructed(measured, assessed):
    evidence = operator_evidence()
    evidence["observed"] = cohort([75] * measured, total=4, assessed=assessed, errors=2)
    report = summarize(evidence)
    observed = report["observed"]
    assert observed["privacy_suppressed"] is True
    for key in (
        "total_cases",
        "cases_with_measured_time",
        "cases_missing_time",
        "cases_assessed_for_errors",
        "cases_missing_error_assessment",
        "median_active_handling_seconds",
        "error_rate_percent",
    ):
        assert observed[key] is None
    assert report["comparison"]["status"] == "privacy_suppressed"
    assert report["comparison"]["median_active_handling_time_reduction_percent"] is None


def test_reportable_missing_coverage_still_cannot_claim_comparison():
    evidence = operator_evidence()
    evidence["observed"] = cohort([75, 75], total=4, assessed=2, errors=1)
    report = summarize(evidence)
    assert report["observed"]["cases_missing_time"] == 2
    assert report["comparison"]["status"] == "insufficient_evidence"


def stratified():
    return {
        "scope": "synthetic",
        "target_percent": 20,
        "strata": {
            "order_review": {
                "baseline": cohort([100] * 4),
                "observed": cohort([70] * 4),
            },
            "damaged_item": {
                "baseline": cohort([200] * 4),
                "observed": cohort([140] * 4),
            },
        },
    }


def test_comparable_stratified_mix_uses_pooled_medians_not_median_of_medians():
    report = summarize(stratified())
    assert report["work_mix_status"] == "matched"
    assert report["baseline"]["median_active_handling_seconds"] == 150
    assert report["observed"]["median_active_handling_seconds"] == 105
    assert report["comparison"]["meets_supplied_target"]
    assert "damaged_item" not in json.dumps(report)
    assert report["gate_decision"] == "not_evaluated"


def test_unequal_mix_cannot_claim_handling_time_improvement():
    evidence = stratified()
    evidence["strata"]["damaged_item"]["observed"] = cohort([140] * 8, total=8, assessed=8)
    report = summarize(evidence)
    assert report["work_mix_status"] == "different"
    assert report["comparison"]["median_active_handling_time_reduction_percent"] is None
    assert report["comparison"]["meets_supplied_target"] is None


def test_sparse_stratum_suppresses_both_pooled_reports():
    evidence = stratified()
    evidence.update(scope="operator_supplied", minimum_reportable_cases=2)
    evidence["strata"]["order_review"]["observed"] = cohort([123.456], total=1, assessed=1)
    report = summarize(evidence)
    assert report["work_mix_status"] == "privacy_suppressed"
    assert report["baseline"]["total_cases"] is None
    assert report["observed"]["median_active_handling_seconds"] is None
    assert "123.456" not in json.dumps(report)


def test_strata_require_complete_coverage_and_fixed_labels():
    evidence = stratified()
    evidence["strata"]["order_review"]["baseline"] = cohort([100] * 3)
    assert summarize(evidence)["work_mix_status"] == "incomplete"
    evidence["strata"]["private-label"] = evidence["strata"]["order_review"]
    with pytest.raises(ValueError):
        summarize(evidence)


def test_required_comparable_cli_refuses_legacy_input(tmp_path, capsys):
    path = tmp_path / "value.json"
    path.write_text(json.dumps(synthetic()))
    assert main([str(path), "--require-comparable-mix"]) == 2
    assert not capsys.readouterr().out
    path.write_text(json.dumps(stratified()))
    assert main([str(path), "--require-comparable-mix"]) == 0
    assert json.loads(capsys.readouterr().out)["work_mix_status"] == "matched"


def test_comparable_required_cli_returns_nonzero_for_different_mix(tmp_path, capsys):
    path = tmp_path / "value.json"
    evidence = stratified()
    evidence["strata"]["damaged_item"]["observed"] = cohort([140] * 8, total=8, assessed=8)
    path.write_text(json.dumps(evidence))
    assert main([str(path), "--require-comparable-mix"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["work_mix_status"] == "different"
    assert report["comparison"]["meets_supplied_target"] is None


def test_operator_value_cli_requires_private_input(tmp_path, capsys):
    tmp_path.chmod(0o700)
    path = tmp_path / "value.json"
    path.write_text(json.dumps(operator_evidence()))
    path.chmod(0o644)
    assert main([str(path)]) == 2
    assert not capsys.readouterr().out
    path.chmod(0o600)
    assert main([str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "operator_supplied"


@pytest.mark.parametrize(
    "before,after,expected",
    [
        ([100] * 4, [80] * 4, True),
        ([0.3] * 4, [0.24] * 4, True),
        ([0.1, 0.1, 0.2, 0.2], [0.1, 0.1, 0.14, 0.14], True),
        ([100] * 4, [80.00000000000001] * 4, False),
        ([100] * 4, [79.99999999999999] * 4, True),
    ],
)
def test_exact_target_boundary_uses_input_medians_not_float_rounding(before, after, expected):
    value = synthetic()
    value["baseline"] = cohort(before)
    value["observed"] = cohort(after)
    report = summarize(value)
    assert report["comparison"]["median_active_handling_time_reduction_percent"] == pytest.approx(
        20
    )
    assert report["comparison"]["meets_supplied_target"] is expected
    assert report["gate_decision"] == "not_evaluated"


def test_nonfinite_relative_result_is_rejected_without_raw_evidence():
    value = synthetic()
    value["baseline"] = cohort([5e-324] * 4)
    value["observed"] = cohort([1e308] * 4)
    with pytest.raises(ValueError, match="finite measurement range"):
        summarize(value)
