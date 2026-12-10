import json

import pytest

from scripts.operating_cost import COST_CATEGORIES, EFFORT_CATEGORIES, assess, main


def evidence():
    return {
        "scope": "synthetic",
        "measurement_basis": "estimate",
        "period_days": 30,
        "currency": "PHP",
        "expenses_minor_units": dict.fromkeys(COST_CATEGORIES, 1000),
        "maintenance_minutes": dict.fromkeys(EFFORT_CATEGORIES, 60),
        "budget_minor_units": 5000,
        "available_maintenance_minutes": 300,
    }


def test_complete_period_uses_exact_units_and_does_not_decide_gate():
    result = assess(evidence())
    assert result["expenses_minor_units"]["total"] == 6000
    assert result["maintenance_minutes"]["total"] == 240
    assert result["budget_remaining_minor_units"] == -1000
    assert result["remaining_maintenance_minutes"] == 60
    assert result["scope"] == "synthetic" and result["measurement_basis"] == "estimate"
    assert result["gate_decision"] == "not_evaluated"


def test_unknown_is_not_zero_or_a_budget_surplus():
    value = evidence()
    value["expenses_minor_units"]["labor"] = None
    value["maintenance_minutes"]["incident_response"] = None
    result = assess(value)
    assert result["expenses_minor_units"] == {
        "known_subtotal": 5000,
        "total": None,
        "missing_categories": ["labor"],
    }
    assert result["budget_remaining_minor_units"] is None
    assert result["remaining_maintenance_minutes"] is None
    value["expenses_minor_units"]["labor"] = 0
    value["maintenance_minutes"]["incident_response"] = 0
    assert assess(value)["budget_remaining_minor_units"] == 0
    assert assess(value)["remaining_maintenance_minutes"] == 120


def test_missing_budget_or_capacity_does_not_invent_comparison():
    value = evidence()
    value.update(
        scope="operator_supplied",
        measurement_basis="observed",
        budget_minor_units=None,
        available_maintenance_minutes=None,
    )
    result = assess(value)
    assert result["measurement_basis"] == "observed"
    assert result["budget_remaining_minor_units"] is None
    assert result["remaining_maintenance_minutes"] is None
    assert result["gate_decision"] == "not_evaluated"


@pytest.mark.parametrize(
    "key,value",
    [
        ("scope", "approved"),
        ("measurement_basis", "verified"),
        ("period_days", True),
        ("period_days", 0),
        ("period_days", 367),
        ("currency", "private-name"),
        ("budget_minor_units", -1),
        ("budget_minor_units", True),
        ("budget_minor_units", 1.5),
        ("available_maintenance_minutes", 10**13),
        ("employee", "synthetic identifier"),
    ],
)
def test_invalid_or_identifying_fields_refused(key, value):
    sample = evidence()
    sample[key] = value
    with pytest.raises(ValueError):
        assess(sample)


def test_unknown_category_and_missing_category_refused():
    value = evidence()
    value["maintenance_minutes"]["person"] = 1
    with pytest.raises(ValueError):
        assess(value)
    value = evidence()
    del value["expenses_minor_units"]["labor"]
    with pytest.raises(ValueError):
        assess(value)


def test_cli_refuses_duplicate_fields_without_echoing_input(tmp_path, capsys):
    path = tmp_path / "cost.json"
    path.write_text(json.dumps(evidence()))
    assert main([str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["gate_decision"] == "not_evaluated"
    path.write_text('{"scope":"synthetic","scope":"private-value"}')
    assert main([str(path)]) == 2
    output = capsys.readouterr()
    assert not output.out and "private-value" not in output.err


def test_operator_cost_cli_requires_private_input(tmp_path, capsys):
    tmp_path.chmod(0o700)
    path = tmp_path / "cost.json"
    path.write_text(json.dumps({**evidence(), "scope": "operator_supplied"}))
    path.chmod(0o644)
    assert main([str(path)]) == 2
    assert not capsys.readouterr().out
    path.chmod(0o600)
    assert main([str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "operator_supplied"
