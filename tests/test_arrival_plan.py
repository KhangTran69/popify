import json

import pytest

from scripts.arrival_plan import load_plan, validate_plan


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
