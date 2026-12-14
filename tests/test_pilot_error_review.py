import json
from pathlib import Path

import pytest

from scripts.pilot_capture import (
    export_capture,
    init_capture,
    publish_plan,
    record_case,
    seal_export,
)
from scripts.pilot_error_review import assess, prepare, seal
from scripts.pilot_value import main


def private_write(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)


def setup_review(tmp_path):
    capture, independent, reviewer = [tmp_path / name for name in ("capture", "selected", "review")]
    for root in (capture, independent, reviewer):
        root.mkdir(mode=0o700)
    protocol = independent / "protocol.txt"
    private_write(protocol, b"Synthetic measurement and rubric revision")
    init_capture(
        capture,
        {"order_review": 1},
        scope="synthetic",
        measurement_revision=1,
        error_rubric_revision=1,
        bound=True,
        protocol_file=protocol,
    )
    publish_plan(capture, expected_protocol=protocol)
    plan = independent / "plan.json"
    private_write(plan, (capture / "plan.json").read_bytes())
    for phase, duration in (("baseline", 100), ("observed", 80)):
        ticks = iter((0, duration * 1_000_000_000))
        record_case(
            capture,
            "order_review",
            phase,
            read_command=lambda _: "finish-ok",
            clock=lambda ticks=ticks: next(ticks),
            expected_plan=plan,
            expected_protocol=protocol,
        )
    export_capture(capture, expected_plan=plan, expected_protocol=protocol)
    source_seal = independent / "source.json"
    seal_export(capture, plan, source_seal, expected_protocol=protocol)
    prepare(reviewer, plan, source_seal)
    source = capture / "evidence.json"
    review = reviewer / "review.json"
    review_seal = independent / "review.json"
    args = [
        str(source),
        "--expected-plan-file",
        str(plan),
        "--expected-export-digest-file",
        str(source_seal),
        "--expected-protocol-file",
        str(protocol),
        "--independent-error-review-file",
        str(review),
        "--expected-error-review-digest-file",
        str(review_seal),
    ]
    return reviewer, plan, source_seal, review_seal, args


@pytest.mark.parametrize("disagreement", [False, True])
def test_independent_review_binds_complete_blind_assessments(tmp_path, capsys, disagreement):
    root, plan, source_seal, review_seal, args = setup_review(tmp_path)
    review = root / "review.json"
    packet = json.loads(review.read_bytes())
    assert packet["assessments"] == {"order_review": {"baseline": [None], "observed": [None]}}
    assert "intervals" not in review.read_text() and "draft" not in review.read_text()
    with pytest.raises(ValueError):
        seal(root, plan, source_seal, review_seal)
    assess(root, plan, source_seal, "order_review", "baseline", 1, False)
    with pytest.raises(ValueError):
        assess(root, plan, source_seal, "order_review", "baseline", 1, True)
    assess(root, plan, source_seal, "order_review", "observed", 1, disagreement)
    seal(root, plan, source_seal, review_seal)
    original = Path(args[0]).read_bytes()
    assert main(args + ["--require-independent-error-review"]) == (2 if disagreement else 0)
    report = json.loads(capsys.readouterr().out)
    assert report["independent_error_review"]["status"] == (
        "disagreement" if disagreement else "matched"
    )
    assert report["independent_error_review"]["reviewer_independence_verified"] is False
    assert report["gate_decision"] == "not_evaluated"
    assert Path(args[0]).read_bytes() == original
    packet["assessments"]["order_review"]["baseline"] = [False]
    private_write(review, json.dumps(packet).encode())
    assert main(args) == 2


def test_independent_review_refuses_changed_selected_plan(tmp_path):
    root, plan, source_seal, _, _ = setup_review(tmp_path)
    changed = json.loads(plan.read_text())
    changed["cohorts"]["order_review"]["baseline"]["case_count"] = 2
    private_write(plan, json.dumps(changed).encode())
    with pytest.raises(ValueError):
        assess(root, plan, source_seal, "order_review", "baseline", 1, False)
