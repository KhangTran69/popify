from pathlib import Path

import pytest

from scripts.manual_observations import (
    PROFILES,
    inspect,
    new_plan,
    record,
    seal,
    validate_plan,
)
from scripts.pilot_capture import publish

REVISION = "a" * 40


def setup(tmp_path, scope="synthetic", profile="accessibility"):
    capture = tmp_path / "capture"
    selected = tmp_path / "selected"
    for directory in (capture, selected):
        directory.mkdir(mode=0o700)
    plan = selected / "plan.json"
    publish(plan, new_plan(profile, REVISION, scope))
    return capture, plan, selected / "seal.json"


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_each_profile_records_fixed_cases_and_retains_unobserved(tmp_path, profile):
    root, plan, selected = setup(tmp_path, profile=profile)
    cases = list(PROFILES[profile])
    record(root, plan, cases[0], "fail")
    with pytest.raises(ValueError):
        seal(root, plan, selected)
    with pytest.raises(ValueError):
        record(root, plan, cases[0], "pass")
    for case in cases[1:]:
        record(root, plan, case, "not_observed")
    seal(root, plan, selected)
    report = inspect(root, plan, selected)
    assert report["record_complete"]
    assert not report["all_reported_pass"]
    assert report["failed_cases"] == [cases[0]]
    assert report["not_observed_cases"] == cases[1:]
    assert report["selected_export_verified"]
    assert not report["external_evidence_verified"]
    assert report["gate_decision"] == "not_evaluated"


def test_operator_observations_require_confirmation_and_selected_plan(tmp_path):
    root, plan, _ = setup(tmp_path, scope="operator_supplied")
    first = next(iter(PROFILES["accessibility"]))
    with pytest.raises(ValueError):
        record(root, plan, first, "pass")
    record(root, plan, first, "pass", confirmed=True)
    alternate = plan.with_name("alternate.json")
    publish(alternate, new_plan("accessibility", REVISION, "operator_supplied"))
    with pytest.raises(ValueError):
        inspect(root, alternate)
    with pytest.raises(ValueError):
        record(root, plan, "unknown", "pass", confirmed=True)


def test_exact_export_bytes_are_selected_not_recreated(tmp_path):
    root, plan, selected = setup(tmp_path, profile="provider_sandbox")
    for case in PROFILES["provider_sandbox"]:
        record(root, plan, case, "pass")
    seal(root, plan, selected)
    report = inspect(root, plan, selected)
    assert report["all_reported_pass"] and not report["external_evidence_verified"]
    state = Path(root) / "observations.json"
    state.write_bytes(state.read_bytes() + b" ")
    with pytest.raises(ValueError):
        inspect(root, plan, selected)


def test_plan_cannot_omit_required_checks_or_use_short_revision():
    plan = new_plan("accessibility", REVISION, "synthetic")
    plan["cases"].pop()
    with pytest.raises(ValueError):
        validate_plan(plan)
    with pytest.raises(ValueError):
        new_plan("accessibility", "abc", "synthetic")
