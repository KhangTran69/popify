import json

import pytest

from scripts.pilot_value import main, summarize


def case(active_ms, *, wait_ms=100_000, error=False):
    return {
        "intervals": [
            {"start_ms": 0, "end_ms": active_ms, "kind": "active"},
            {"start_ms": active_ms, "end_ms": active_ms + wait_ms, "kind": "waiting"},
            {
                "start_ms": active_ms + wait_ms + 10_000,
                "end_ms": active_ms * 2 + wait_ms + 10_000,
                "kind": "active",
            },
        ],
        "error": error,
    }


def cohort(cases, revision=1, rubric=1):
    return {"measurement_revision": revision, "error_rubric_revision": rubric, "cases": cases}


def fixture():
    return {
        "scope": "synthetic",
        "sessions": {
            "order_review": {
                "baseline": cohort([case(50_000), case(50_000, error=True)]),
                "observed": cohort([case(35_000), case(35_000)]),
            },
        },
    }


def test_active_interval_comparison_excludes_waiting_and_gaps():
    result = summarize(fixture())
    assert result["baseline"]["median_active_handling_seconds"] == 100
    assert result["observed"]["median_active_handling_seconds"] == 70
    assert result["comparison"]["median_active_handling_time_reduction_percent"] == pytest.approx(
        30
    )
    assert result["comparison"]["error_rate_change_percentage_points"] == -50
    assert result["comparison"]["meets_supplied_target"] is None
    assert result["measurement_protocol_status"] == result["work_mix_status"] == "matched"
    assert result["gate_decision"] == "not_evaluated"
    assert "start_ms" not in json.dumps(result)


@pytest.mark.parametrize("field", ["measurement_revision", "error_rubric_revision"])
def test_different_protocol_revisions_prevent_comparison(field):
    value = fixture()
    value["sessions"]["order_review"]["observed"][field] = 2
    result = summarize(value)
    assert result["comparison"]["status"] == "noncomparable_measurement_protocol"
    assert result["comparison"]["median_active_handling_time_reduction_percent"] is None
    assert result["comparison"]["error_rate_change_percentage_points"] is None


@pytest.mark.parametrize(
    "interval",
    [
        {"start_ms": 1, "end_ms": 2, "kind": "active"},
        {"start_ms": 50_000, "end_ms": 50_000, "kind": "active"},
        {"start_ms": 50_000, "end_ms": 60_000, "kind": "other"},
        {"start_ms": 50_000, "end_ms": True, "kind": "active"},
        {"start_ms": 50_000, "end_ms": 2**53, "kind": "active"},
        {"start_ms": 50_000, "end_ms": 60_000, "kind": "active", "case_id": 1},
    ],
)
def test_overlapping_or_invalid_observations_are_refused(interval):
    value = fixture()
    value["sessions"]["order_review"]["observed"]["cases"][0]["intervals"][1] = interval
    with pytest.raises(ValueError):
        summarize(value)


def test_missing_observation_stays_in_denominator():
    value = fixture()
    value["sessions"]["order_review"]["observed"]["cases"][0] = {
        "intervals": None,
        "error": None,
    }
    result = summarize(value)
    assert result["observed"]["total_cases"] == 2
    assert result["observed"]["cases_missing_time"] == 1
    assert result["observed"]["cases_missing_error_assessment"] == 1
    assert result["comparison"]["meets_supplied_target"] is None


def test_waiting_only_is_not_zero_active_time():
    value = fixture()
    value["sessions"]["order_review"]["observed"]["cases"][0]["intervals"] = [
        {"start_ms": 0, "end_ms": 10_000, "kind": "waiting"}
    ]
    result = summarize(value)
    assert result["observed"]["cases_missing_time"] == 1
    assert result["work_mix_status"] == "incomplete"


def test_session_cli_requires_private_operator_input_and_preserves_suppression(tmp_path, capsys):
    tmp_path.chmod(0o700)
    path = tmp_path / "sessions.json"
    value = fixture()
    value.update(scope="operator_supplied", minimum_reportable_cases=2)
    path.write_text(json.dumps(value))
    path.chmod(0o644)
    assert main([str(path), "--require-session-evidence"]) == 2
    assert not capsys.readouterr().out
    path.chmod(0o600)
    assert main([str(path), "--require-session-evidence"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["baseline"]["error_metrics_suppressed"]
    assert result["comparison"]["error_rate_change_percentage_points"] is None
    assert result["comparison"]["meets_supplied_target"] is None
    value["sessions"]["order_review"]["observed"]["measurement_revision"] = 2
    path.write_text(json.dumps(value))
    assert main([str(path), "--require-session-evidence"]) == 2
    assert json.loads(capsys.readouterr().out)["measurement_protocol_status"] == "different"


@pytest.mark.parametrize("observed_ms,expected", [(40_000, True), (40_001, False)])
def test_session_target_comparison_is_exact_at_millisecond_resolution(observed_ms, expected):
    value = fixture()
    value["target_percent"] = 20
    value["sessions"]["order_review"]["observed"]["cases"] = [
        case(observed_ms),
        case(observed_ms),
    ]
    report = summarize(value)
    assert report["comparison"]["meets_supplied_target"] is expected
    assert report["gate_decision"] == "not_evaluated"
    assert report["measurement_protocol_status"] == "matched"
    if expected:
        assert report["comparison"]["median_active_handling_time_reduction_percent"] == 20
