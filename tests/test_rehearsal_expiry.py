"""Recovery rehearsal expiry and bound receiver downgrade regressions."""

import json
import os

import pytest

from scripts import check_operations, delivery_evidence, recovery_health, stack_health


def save(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def snapshot():
    return {"status": "healthy", "alerts": []}


@pytest.mark.parametrize("kind", ["postgres", "stack"])
def test_fresh_health_receipt_cannot_extend_rehearsal_or_clear_incident(
    tmp_path, monkeypatch, kind
):
    module = recovery_health if kind == "postgres" else stack_health
    project = (
        check_operations.add_recovery_health
        if kind == "postgres"
        else check_operations.add_stack_health
    )
    prefix = "recovery" if kind == "postgres" else "stack"
    verify = "verify_set" if kind == "postgres" else "verify_stack"
    monkeypatch.setattr(module, verify, lambda *_: {"fixture": True})
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir(mode=0o700)
    second.mkdir(mode=0o700)
    witness, status, outbox = (tmp_path / name for name in ("witness", "health", "outbox"))
    digest = "a" * 64
    evidence = {
        "version": 2,
        "catalog_sha256": digest,
        "scope": "operator_supplied",
        "last_verified_epoch": 950,
        "loss_epoch": 975,
        "restored_epoch": 1000,
        "status": "passed",
    }
    save(witness, evidence)

    def publish(now):
        return module.publish(
            status,
            first,
            second,
            digest,
            witness,
            maximum_rehearsal_age=60,
            now=now,
            require_distinct_device=False,
            require_measured_rehearsal=True,
        )

    result = publish(1059)
    assert result["rehearsal_valid_until_epoch"] == 1060
    assert module.read_status(status, 1060, 60)["rehearsal"] == "passed"
    assert module.read_status(status, 1061, 60)["rehearsal"] == "unavailable"
    now = 1061
    monkeypatch.setattr(check_operations.time, "time", lambda: now)
    initial = snapshot()
    project(initial, status, 60, now, require_measured_rehearsal=True)
    events = check_operations.update_outbox(outbox, initial)
    assert [event["code"] for event in events] == [prefix + "_rehearsal_failed"]
    for event in events:
        check_operations.update_outbox(outbox, acknowledge=event["event_id"])
    legacy = {
        name: value for name, value in result.items() if name != "rehearsal_valid_until_epoch"
    }
    legacy["version"] = 3
    save(status, legacy)
    missing = snapshot()
    project(missing, status, 60, now, require_measured_rehearsal=True)
    assert not any(
        event["transition"] == "resolved"
        for event in check_operations.update_outbox(outbox, missing)
    )
    now = 1062
    save(witness, {**evidence, "restored_epoch": now})
    publish(now)
    recovered = snapshot()
    project(recovered, status, 60, now, require_measured_rehearsal=True)
    assert any(
        event["code"] == prefix + "_rehearsal_failed" and event["transition"] == "resolved"
        for event in check_operations.update_outbox(outbox, recovered)
    )


def test_recovery_witness_with_extra_link_cannot_report_pass(tmp_path):
    witness = tmp_path / "witness"
    save(
        witness,
        {
            "version": 2,
            "catalog_sha256": "a" * 64,
            "scope": "operator_supplied",
            "last_verified_epoch": 950,
            "loss_epoch": 975,
            "restored_epoch": 1000,
            "status": "passed",
        },
    )
    os.link(witness, tmp_path / "alias")
    assert recovery_health.measured_rehearsal(witness, "a" * 64, 1000, 60) == (
        "unavailable",
        "unavailable",
    )


def test_bound_receiver_observation_needs_expected_receiver(tmp_path):
    path = tmp_path / "outbox"
    binding = "a" * 64
    delivery_evidence.enforce_selection(path, binding, initialize=True)
    delivery_evidence.record(path, "https", 1000, binding=binding)
    assert delivery_evidence.inspect(path, "https", 1000, 60)["status"] == "unobserved"
    assert (
        delivery_evidence.inspect(path, "https", 1000, 60, expected_binding=binding)["status"]
        == "observed"
    )
