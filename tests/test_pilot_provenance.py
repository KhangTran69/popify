"""Synthetic provenance tests; independent custody remains an external requirement."""

import json

import pytest

from scripts.pilot_capture import (
    export_capture,
    init_capture,
    mark_missing,
    publish_plan,
    record_case,
    seal_export,
)
from scripts.pilot_value import main


def initialize(root):
    root.mkdir(mode=0o700)
    init_capture(
        root,
        {"order_review": 1},
        scope="synthetic",
        measurement_revision=1,
        error_rubric_revision=2,
        target=20,
        bound=True,
    )


def copy_private(source, output):
    output.write_bytes(source.read_bytes())
    output.chmod(0o600)


def observe(root, phase, plan, seconds):
    times = iter((0, seconds * 1_000_000_000))
    record_case(
        root,
        "order_review",
        phase,
        read_command=lambda _: "finish-ok",
        clock=lambda: next(times),
        expected_plan=plan,
    )


def test_bound_capture_rejects_missing_or_other_generation_plan(tmp_path):
    root, other = tmp_path / "capture", tmp_path / "other"
    initialize(root)
    initialize(other)
    publish_plan(root)
    publish_plan(other)
    with pytest.raises(ValueError, match="selected plan"):
        mark_missing(root, "order_review", "baseline")
    with pytest.raises(ValueError, match="preregistration"):
        mark_missing(root, "order_review", "baseline", expected_plan=other / "plan.json")
    observe(root, "baseline", root / "plan.json", 100)
    with pytest.raises(ValueError, match="before any observations"):
        publish_plan(root)


def test_selected_plan_and_export_bind_evaluation_without_disclosure(tmp_path, capsys):
    root, review = tmp_path / "capture", tmp_path / "review"
    initialize(root)
    review.mkdir(mode=0o700)
    publish_plan(root)
    plan = review / "plan.json"
    copy_private(root / "plan.json", plan)
    observe(root, "baseline", plan, 100)
    observe(root, "observed", plan, 80)
    export_capture(root, expected_plan=plan)
    seal = review / "seal.json"
    seal_export(root, plan, seal)
    with pytest.raises(FileExistsError):
        seal_export(root, plan, seal)
    source = root / "evidence.json"
    args = [
        str(source),
        "--expected-plan-file",
        str(plan),
        "--expected-export-digest-file",
        str(seal),
    ]
    assert main([str(source)]) == 2
    assert main(args) == 0
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["plan_binding_status"] == report["export_binding_status"] == "matched"
    assert report["comparison"]["meets_supplied_target"] is True
    assert report["gate_decision"] == "not_evaluated"
    assert json.loads(plan.read_text())["capture_binding"] not in output
    assert json.loads(seal.read_text())["sha256"] not in output

    value = json.loads(source.read_text())
    value["target_percent"] = 10
    source.write_text(json.dumps(value))
    assert main(args) == 2
    assert main(args[:3]) == 2
    assert not capsys.readouterr().out


def test_bound_capture_detects_changed_denominator_before_observation(tmp_path):
    root = tmp_path / "capture"
    initialize(root)
    publish_plan(root)
    path = root / "capture.json"
    value = json.loads(path.read_text())
    cohort = value["sessions"]["order_review"]["baseline"]
    cohort["cases"].append({"state": "unobserved", "intervals": None, "error": None})
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="preregistration"):
        mark_missing(root, "order_review", "baseline", expected_plan=root / "plan.json")


def test_plan_changed_during_observation_leaves_recording_marker(tmp_path):
    from scripts.pilot_capture import read_state

    root = tmp_path / "capture"
    initialize(root)
    publish_plan(root)
    plan = root / "plan.json"
    original = plan.read_bytes()

    def finish(_prompt):
        value = json.loads(original)
        value["target_percent"] = 10
        plan.write_text(json.dumps(value))
        return "finish-ok"

    timer = iter((0, 100_000_000_000))
    with pytest.raises(ValueError, match="preregistration"):
        record_case(
            root,
            "order_review",
            "baseline",
            read_command=finish,
            clock=lambda: next(timer),
            expected_plan=plan,
        )
    plan.write_bytes(original)
    state = read_state(root)
    case = state["sessions"]["order_review"]["baseline"]["cases"][0]
    assert case == {"state": "recording", "intervals": None, "error": None}
    with pytest.raises(ValueError, match="interrupted"):
        observe(root, "baseline", plan, 100)
    mark_missing(root, "order_review", "baseline", expected_plan=plan)


@pytest.mark.parametrize("scope, expected", [("synthetic", 2), ("operator_supplied", 0)])
def test_finalized_operator_mode_requires_both_bindings_and_correct_scope(
    tmp_path, capsys, scope, expected
):
    # Both branches use simulated clocks and fixtures; no actual merchant evidence.
    root, review = tmp_path / "capture", tmp_path / "review"
    root.mkdir(mode=0o700)
    review.mkdir(mode=0o700)
    options = {"minimum": 2, "confirmed": True} if scope == "operator_supplied" else {}
    init_capture(
        root,
        {"order_review": 2},
        scope=scope,
        measurement_revision=1,
        error_rubric_revision=2,
        bound=True,
        **options,
    )
    publish_plan(root)
    plan = review / "plan.json"
    copy_private(root / "plan.json", plan)
    for _ in range(2):
        observe(root, "baseline", plan, 100)
        observe(root, "observed", plan, 80)
    export_capture(root, expected_plan=plan)
    seal = review / "seal.json"
    seal_export(root, plan, seal)
    args = [str(root / "evidence.json"), "--require-finalized-operator-evidence"]
    assert main(args) == 2
    assert main([*args, "--expected-plan-file", str(plan)]) == 2
    assert not capsys.readouterr().out
    assert (
        main([*args, "--expected-plan-file", str(plan), "--expected-export-digest-file", str(seal)])
        == expected
    )
    output = capsys.readouterr().out
    if expected == 0:
        report = json.loads(output)
        assert report["gate_decision"] == "not_evaluated"
        assert report["comparison"]["meets_supplied_target"] is None
        assert report["comparison"]["error_rate_change_percentage_points"] is None
    else:
        assert not output
