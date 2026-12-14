import json

import pytest

from scripts.arrival_plan import (
    arrival_summary,
    checked_timings,
    compile_histogram,
    load_plan,
    validate_plan,
)


def fixture():
    return {
        "order_offsets_seconds": [0, 0, 60, 60],
        "independent_support_offsets_seconds": [5, 5, 65],
        "deadline_seconds": 240,
    }


def test_bounded_bursts_and_empty_independent_cohort(tmp_path):
    path = tmp_path / "plan.json"
    plan = fixture()
    path.write_text(json.dumps(plan))
    assert load_plan(path) == ((0, 0, 60, 60), (5, 5, 65), 240)
    plan["independent_support_offsets_seconds"] = []
    assert validate_plan(plan)[1] == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("order_offsets_seconds", []),
        ("order_offsets_seconds", [0, True]),
        ("order_offsets_seconds", [1, 0]),
        ("order_offsets_seconds", [0] * 101),
        ("order_offsets_seconds", [601]),
        ("independent_support_offsets_seconds", [0.5]),
        ("deadline_seconds", 100),
        ("deadline_seconds", 181),
        ("deadline_seconds", 901),
        ("merchant", "private"),
    ],
)
def test_invalid_or_identifying_plan_refused(field, value):
    plan = fixture()
    plan[field] = value
    with pytest.raises(ValueError):
        validate_plan(plan)


def test_duplicate_or_oversized_json_refused(tmp_path):
    path = tmp_path / "plan.json"
    path.write_text('{"deadline_seconds":120,"deadline_seconds":240}')
    with pytest.raises(ValueError, match="Duplicate"):
        load_plan(path)
    path.write_bytes(b" " * 16385)
    with pytest.raises(ValueError, match="size"):
        load_plan(path)


def test_observed_arrival_summary_measures_actual_scheduling_delay():
    result = arrival_summary((0, 0, 60), (0.1, 0.9, 62.1))
    assert result == {
        "samples": 3,
        "planned_first_seconds": 0,
        "planned_last_seconds": 60,
        "observed_first_seconds": 0.1,
        "observed_last_seconds": 62.1,
        "start_delay_p95_seconds": 2.1,
        "start_delay_max_seconds": 2.1,
    }
    assert arrival_summary((), ()) is None


@pytest.mark.parametrize(
    "planned,actual",
    [
        ((0,), ()),
        ((0, 2), (0, 1)),
        ((0, 2), (3, 2)),
        ((0,), (float("nan"),)),
        ((0,), (float("inf"),)),
        ((0,), (True,)),
    ],
)
def test_invalid_arrival_measurements_are_not_reported_as_success(planned, actual):
    with pytest.raises(ValueError):
        arrival_summary(planned, actual)


@pytest.mark.parametrize("sample", [[], [-1], [float("inf")], [float("nan")], [True]])
def test_invalid_latency_samples_fail_closed(sample):
    with pytest.raises(ValueError):
        checked_timings(sample)


def histogram():
    return {
        "scope": "synthetic",
        "bin_seconds": 10,
        "placement": "burst",
        "deadline_seconds": 240,
        "bins": [
            {"start_seconds": 0, "orders": 3, "independent_support": 2},
            {"start_seconds": 60, "orders": 2, "independent_support": 0},
        ],
    }


def test_aggregate_histogram_preserves_counts_and_supports_synthetic_shape(tmp_path):
    data = histogram()
    assert compile_histogram(data) == ((0, 0, 0, 60, 60), (0, 0), 240)
    data["placement"] = "spread"
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(data))
    assert load_plan(path) == ((0, 3, 6, 60, 65), (0, 5), 240)


def test_operator_histogram_requires_reporting_minimum_and_rejects_small_cells():
    data = histogram()
    data["scope"] = "operator_supplied"
    with pytest.raises(ValueError):
        compile_histogram(data)
    data["minimum_reportable_cases"] = 2
    assert len(compile_histogram(data)[0]) == 5
    data["bins"][0]["orders"] = 1
    with pytest.raises(ValueError):
        compile_histogram(data)


@pytest.mark.parametrize("bad", [True, -1, 101, 1.5])
def test_histogram_rejects_invalid_counts(bad):
    data = histogram()
    data["bins"][0]["orders"] = bad
    with pytest.raises(ValueError):
        compile_histogram(data)


def test_histogram_refuses_repeated_bins_and_identifiers():
    data = histogram()
    data["bins"].append(data["bins"][0])
    with pytest.raises(ValueError):
        compile_histogram(data)
    data = histogram()
    data["bins"][0]["customer"] = "private"
    with pytest.raises(ValueError):
        compile_histogram(data)


def test_concurrent_arrival_summary_preserves_planned_pairing_despite_start_reordering():
    result = arrival_summary((0, 1), (4, 3), require_ordered=False)
    assert result["observed_first_seconds"] == 3
    assert result["observed_last_seconds"] == 4
    assert result["start_delay_p95_seconds"] == 4
    with pytest.raises(ValueError):
        arrival_summary((0, 3), (4, 2), require_ordered=False)


def test_operator_histogram_loader_refuses_shared_input(tmp_path):
    tmp_path.chmod(0o700)
    data = histogram()
    data.update(scope="operator_supplied", minimum_reportable_cases=2)
    path = tmp_path / "arrivals.json"
    path.write_text(json.dumps(data))
    path.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        load_plan(path)
    path.chmod(0o600)
    assert load_plan(path) == ((0, 0, 0, 60, 60), (0, 0), 240)


def test_supplied_fidelity_limit_uses_unrounded_actual_start_delay():
    result = arrival_summary((0, 1), (0, 2.0001), maximum_start_delay=1)
    assert result["start_delay_max_seconds"] == 1
    assert result["within_supplied_start_delay"] is False
    assert arrival_summary((0, 1), (0, 2), maximum_start_delay=1)["within_supplied_start_delay"]
    with pytest.raises(ValueError):
        arrival_summary((0,), (0,), maximum_start_delay=float("nan"))
