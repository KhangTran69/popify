"""Generation changes cannot silently resolve incidents using a different receipt."""

import json

import pytest

from scripts import check_operations, recovery_health, stack_health
from scripts.recovery_binding import generation_binding, main, publish_expected, read_expected


def save(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


@pytest.mark.parametrize("kind", ["postgres", "stack"])
def test_generation_binding_preserves_incidents_until_matching_receipt(tmp_path, monkeypatch, kind):
    key = tmp_path / "private-key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    selected, old, receipt, outbox = (
        tmp_path / name for name in ("selected", "old", "health", "outbox")
    )
    first_digest, current_digest = "a" * 64, "b" * 64
    publish_expected(old, key, kind, first_digest)
    publish_expected(selected, key, kind, current_digest)
    first_binding = read_expected(old)
    current_binding = read_expected(selected)
    assert first_binding != current_binding
    module = recovery_health if kind == "postgres" else stack_health
    project = (
        check_operations.add_recovery_health
        if kind == "postgres"
        else check_operations.add_stack_health
    )
    prefix = "recovery" if kind == "postgres" else "stack"
    healthy = {
        "version": 4,
        "checked_at_epoch": 1000,
        "integrity": "verified",
        "redundancy": "verified",
        "key_usability": "verified",
        "rehearsal": "passed",
        "rehearsal_scope": "operator_supplied",
        "generation_binding": current_binding,
    }
    if kind == "stack":
        healthy.update(point_scope="operator_supplied", point_age_seconds=1)
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    save(
        receipt,
        {
            **healthy,
            "integrity": "failed",
            "redundancy": "failed",
            "key_usability": "unavailable",
            **(
                {"point_scope": "unavailable", "point_age_seconds": None} if kind == "stack" else {}
            ),
        },
    )
    initial = {"status": "healthy", "alerts": []}
    project(initial, receipt, 60, 1000, expected_binding_file=selected)
    events = check_operations.update_outbox(outbox, initial)
    assert prefix + "_chain_failed" in {event["code"] for event in events}
    for event in events:
        check_operations.update_outbox(outbox, acknowledge=event["event_id"])
    for wrong in (
        {**healthy, "generation_binding": first_binding},
        {
            key: value
            for key, value in {**healthy, "version": 3}.items()
            if key != "generation_binding"
        },
    ):
        save(receipt, wrong)
        assert module.read_status(receipt, 1000, 60, expected_binding_file=selected) is None
        unknown = {"status": "healthy", "alerts": []}
        project(unknown, receipt, 60, 1000, expected_binding_file=selected)
        assert [item["code"] for item in unknown["alerts"]] == [prefix + "_health_stale"]
        pending = check_operations.update_outbox(outbox, unknown)
        assert prefix + "_chain_failed" in unknown["unconfirmed_alert_codes"]
        assert not any(event["transition"] == "resolved" for event in pending)
        assert current_binding not in json.dumps(unknown)
    save(receipt, healthy)
    assert module.read_status(receipt, 1000, 60) is None
    observed = module.read_status(receipt, 1000, 60, expected_binding_file=selected)
    assert observed["integrity"] == "verified" and "generation_binding" not in observed
    recovered = {"status": "healthy", "alerts": []}
    project(recovered, receipt, 60, 1000, expected_binding_file=selected)
    events = check_operations.update_outbox(outbox, recovered)
    assert any(
        event["code"] == prefix + "_chain_failed" and event["transition"] == "resolved"
        for event in events
    )


@pytest.mark.parametrize("kind", ["postgres", "stack"])
def test_publisher_binds_exact_digest_and_redacts_cli_status(tmp_path, monkeypatch, capsys, kind):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    primary, secondary = tmp_path / "primary", tmp_path / "secondary"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    module = recovery_health if kind == "postgres" else stack_health
    function = "verify_set" if kind == "postgres" else "verify_stack"
    monkeypatch.setattr(module, function, lambda *_: {"synthetic": True})
    digest = "a" * 64
    receipt, witness = tmp_path / "health", tmp_path / "rehearsal"
    save(
        witness,
        {
            "version": 2,
            "catalog_sha256": digest,
            "scope": "operator_supplied",
            "last_verified_epoch": 990,
            "loss_epoch": 991,
            "restored_epoch": 1000,
            "status": "passed",
        },
    )
    options = {
        "maximum_rehearsal_age": 60,
        "now": 1000,
        "require_distinct_device": False,
        "binding_key_file": key,
    }
    with pytest.raises(ValueError, match="measured rehearsal"):
        module.publish(receipt, primary, secondary, digest, witness, **options)
    assert not receipt.exists()
    result = module.publish(
        receipt, primary, secondary, digest, witness, require_measured_rehearsal=True, **options
    )
    assert result["version"] == 6
    binding = generation_binding(key, kind, digest)
    assert result["generation_binding"] == binding
    assert digest not in receipt.read_text()
    before = receipt.read_bytes()
    unbound = {k: v for k, v in options.items() if k != "binding_key_file"}
    with pytest.raises(ValueError, match="cannot be downgraded"):
        module.publish(
            receipt,
            primary,
            secondary,
            digest,
            witness,
            require_measured_rehearsal=True,
            **unbound,
        )
    assert receipt.read_bytes() == before
    expected = tmp_path / "expected"
    args = [
        "--kind",
        kind,
        "--expected-sha256",
        digest,
        "--key-file",
        str(key),
        "--output",
        str(expected),
        "--confirm-approved-generation",
    ]
    assert main(args) == 0
    assert read_expected(expected) == binding
    assert main(args) == 2
    assert binding not in capsys.readouterr().out
    assert generation_binding(key, "stack" if kind == "postgres" else "postgres", digest) != binding
    assert module.read_status(receipt, 1000, 60, expected_binding_file=expected)
    expected.chmod(0o644)
    assert module.read_status(receipt, 1000, 60, expected_binding_file=expected) is None


@pytest.mark.parametrize("kind", ["postgres", "stack"])
def test_bound_health_command_never_prints_generation_token(tmp_path, monkeypatch, capsys, kind):
    module = recovery_health if kind == "postgres" else stack_health
    receipt = {
        "version": 4,
        "integrity": "verified",
        "redundancy": "verified",
        "rehearsal": "passed",
        "key_usability": "verified",
        "generation_binding": "a" * 64,
    }
    monkeypatch.setattr(module, "publish", lambda *args, **kwargs: receipt)
    assert (
        module.main(
            [
                str(tmp_path / "primary"),
                str(tmp_path / "secondary"),
                "--expected-sha256",
                "b" * 64,
                "--rehearsal-file",
                str(tmp_path / "rehearsal"),
                "--status-file",
                str(tmp_path / "health"),
                "--max-rehearsal-age-seconds",
                "60",
                "--require-measured-rehearsal",
                "--generation-binding-key-file",
                str(tmp_path / "key"),
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report == {key: value for key, value in receipt.items() if key != "generation_binding"}


@pytest.mark.parametrize("kind", ["postgres", "stack"])
def test_selected_generation_can_advance_without_downgrading(tmp_path, monkeypatch, kind):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    primary, secondary = tmp_path / "primary", tmp_path / "secondary"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    module = recovery_health if kind == "postgres" else stack_health
    function = "verify_set" if kind == "postgres" else "verify_stack"
    monkeypatch.setattr(module, function, lambda *_: {"synthetic": True})
    receipt, witness = tmp_path / "health", tmp_path / "rehearsal"
    old, new = tmp_path / "old", tmp_path / "new"
    options = {
        "maximum_rehearsal_age": 60,
        "require_distinct_device": False,
        "require_measured_rehearsal": True,
        "binding_key_file": key,
    }
    for digest, selected, now in (("a" * 64, old, 1000), ("b" * 64, new, 1001)):
        save(
            witness,
            {
                "version": 2,
                "catalog_sha256": digest,
                "scope": "operator_supplied",
                "last_verified_epoch": now - 10,
                "loss_epoch": now - 9,
                "restored_epoch": now,
                "status": "passed",
            },
        )
        publish_expected(selected, key, kind, digest)
        module.publish(receipt, primary, secondary, digest, witness, now=now, **options)
        assert module.read_status(receipt, now, 60, expected_binding_file=selected)
    assert module.read_status(receipt, 1001, 60, expected_binding_file=old) is None
    assert module.read_status(receipt, 1001, 60) is None
