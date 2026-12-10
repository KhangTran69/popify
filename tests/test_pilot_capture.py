"""Private capture exercises use deterministic synthetic clocks, not merchants."""

import json

import pytest

from scripts.archive_lifecycle import custody_lock
from scripts.pilot_capture import (
    capture_status,
    export_capture,
    init_capture,
    mark_missing,
    read_state,
    record_case,
)
from scripts.pilot_value import main, summarize


def initialize(root, **changes):
    options = {
        "scope": "synthetic",
        "measurement_revision": 1,
        "error_rubric_revision": 2,
        "target": 20,
    }
    options.update(changes)
    init_capture(root, {"order_review": 1}, **options)


def observe(root, phase, commands, milliseconds):
    timer = iter(ms * 1_000_000 for ms in milliseconds)
    commands = iter(commands)
    record_case(
        root,
        "order_review",
        phase,
        read_command=lambda _prompt: next(commands),
        clock=lambda: next(timer),
    )


def test_preregistered_capture_exports_comparable_relative_observations(tmp_path, capsys):
    initialize(tmp_path)
    observe(
        tmp_path,
        "baseline",
        ["waiting", "active", "pause", "active", "finish-ok"],
        [100_000, 110_000, 140_000, 180_000, 210_000, 260_000],
    )
    observe(tmp_path, "observed", ["finish-ok"], [300_000, 380_000])
    report = capture_status(tmp_path)
    assert report["cohorts"]["order_review"]["baseline"]["recorded"] == 1
    assert "intervals" not in json.dumps(report)
    export_capture(tmp_path)
    source = tmp_path / "evidence.json"
    assert source.stat().st_mode & 0o777 == 0o600
    value = json.loads(source.read_text())
    result = summarize(value)
    assert result["baseline"]["median_active_handling_seconds"] == 100
    assert result["observed"]["median_active_handling_seconds"] == 80
    assert result["comparison"]["meets_supplied_target"] is True
    assert result["gate_decision"] == "not_evaluated"
    assert main([str(source), "--require-session-evidence"]) == 0
    assert json.loads(capsys.readouterr().out)["work_mix_status"] == "matched"
    before = source.read_bytes()
    with pytest.raises(FileExistsError):
        export_capture(tmp_path)
    assert source.read_bytes() == before


def test_interrupted_observation_cannot_be_retimed_or_omitted(tmp_path):
    initialize(tmp_path)

    def interrupted(_prompt):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        record_case(
            tmp_path,
            "order_review",
            "baseline",
            read_command=interrupted,
            clock=lambda: 100_000_000,
        )
    state = read_state(tmp_path)
    case = state["sessions"]["order_review"]["baseline"]["cases"][0]
    assert case == {"state": "recording", "intervals": None, "error": None}
    with pytest.raises(ValueError, match="interrupted"):
        observe(tmp_path, "observed", ["finish-ok"], [0, 80_000])
    with pytest.raises(ValueError, match="Finalize"):
        export_capture(tmp_path)
    mark_missing(tmp_path, "order_review", "baseline")
    with pytest.raises(ValueError, match="No unobserved"):
        observe(tmp_path, "baseline", ["finish-ok"], [0, 100_000])
    observe(tmp_path, "observed", ["finish-ok"], [0, 80_000])
    export_capture(tmp_path)
    result = summarize(json.loads((tmp_path / "evidence.json").read_text()))
    assert result["baseline"]["total_cases"] == 1
    assert result["baseline"]["cases_missing_time"] == 1
    assert result["work_mix_status"] == "incomplete"
    assert result["comparison"]["meets_supplied_target"] is None


def test_private_capture_refuses_concurrent_or_overwritten_state(tmp_path):
    initialize(tmp_path)
    state = tmp_path / "capture.json"
    before = state.read_bytes()
    with pytest.raises(FileExistsError):
        initialize(tmp_path)
    with custody_lock(tmp_path), pytest.raises(BlockingIOError):
        mark_missing(tmp_path, "order_review", "baseline")
    assert state.read_bytes() == before
    state.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        read_state(tmp_path)


def test_operator_scope_requires_confirmation_and_keeps_reporting_floor(tmp_path):
    with pytest.raises(ValueError, match="confirmation"):
        initialize(tmp_path, scope="operator_supplied", minimum=2)
    assert not (tmp_path / "capture.json").exists()
    initialize(tmp_path, scope="operator_supplied", minimum=2, confirmed=True)
    observe(tmp_path, "baseline", ["finish-ok"], [0, 100_000])
    observe(tmp_path, "observed", ["finish-ok"], [0, 80_000])
    export_capture(tmp_path)
    result = summarize(json.loads((tmp_path / "evidence.json").read_text()))
    assert result["scope"] == "operator_supplied"
    assert result["comparison"]["status"] == "privacy_suppressed"
    assert result["comparison"]["meets_supplied_target"] is None


def test_clock_rollback_leaves_unmeasured_observation(tmp_path):
    initialize(tmp_path)
    with pytest.raises(ValueError, match="clock"):
        observe(tmp_path, "baseline", ["finish-ok"], [10, 9])
    mark_missing(tmp_path, "order_review", "baseline", error=True)
    case = read_state(tmp_path)["sessions"]["order_review"]["baseline"]["cases"][0]
    assert case == {"state": "missing", "intervals": None, "error": True}
