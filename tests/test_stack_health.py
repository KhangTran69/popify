"""Full-stack health must stay fail-closed and survive monitor/replay cycles."""

import json
import subprocess

import pytest

from scripts import check_operations, relay_alerts, stack_health


def store(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def make_env(tmp_path):
    primary, second, status, keyring = [
        tmp_path / x for x in ("primary", "second", "health", "keyring")
    ]
    for path in (primary, second, status, keyring):
        path.mkdir(mode=0o700)
    digest = "a" * 64
    rehearsal = status / "rehearsal.json"
    store(
        rehearsal,
        {
            "version": 1,
            "catalog_sha256": digest,
            "completed_at_epoch": 1000,
            "status": "passed",
            "duration_seconds": 5,
        },
    )
    return primary, second, status, keyring, digest, rehearsal


def test_full_stack_custody_receipt_and_monitor_durable_transitions(tmp_path, monkeypatch):
    primary, second, directory, keyring, digest, rehearsal = make_env(tmp_path)
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    monkeypatch.setattr(
        stack_health, "verify_stack", lambda *args: {"version": 1, "synthetic": True}
    )
    monkeypatch.setattr(
        stack_health, "verify_stack_keys", lambda *args, **kwargs: {"status": "verified"}
    )
    path = directory / "status.json"
    outbox = directory / "outbox.json"
    result = stack_health.publish(
        path,
        primary,
        second,
        digest,
        rehearsal,
        maximum_rehearsal_age=3600,
        now=1000,
        keyring=keyring,
        require_distinct_device=False,
    )
    assert result == {
        "version": 1,
        "checked_at_epoch": 1000,
        "integrity": "verified",
        "redundancy": "verified",
        "rehearsal": "passed",
        "key_usability": "verified",
    }
    assert not any(text in path.read_text() for text in (digest, str(keyring), str(primary)))
    assert stack_health.read_status(path, 1000, 3600)["redundancy"] == "verified"

    monkeypatch.setattr(
        stack_health,
        "verify_stack_keys",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(2, "gpg private key")
        ),
    )
    failure = stack_health.publish(
        path,
        primary,
        second,
        digest,
        rehearsal,
        maximum_rehearsal_age=3600,
        now=1001,
        keyring=keyring,
        require_distinct_device=False,
    )
    assert failure["key_usability"] == "failed"
    assert "gpg private" not in path.read_text()
    alert = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(alert, path, 60, 1001)
    pending = check_operations.update_outbox(outbox, alert)
    assert [e["code"] for e in pending] == ["stack_key_unusable"]
    assert check_operations.update_outbox(outbox, alert) == pending
    assert set(json.loads(relay_alerts.remote_event_bytes(pending[0]))) == {
        "event_id",
        "code",
        "severity",
        "transition",
        "observed_at_epoch",
    }
    assert relay_alerts.relay_with_retry(outbox, lambda e: None, now=lambda: 1001)["delivered"] == 1

    # A missing, future, or stale receipt retains previous open conditions.
    for i, seen in enumerate((1000, 1100)):
        check = {"status": "healthy", "alerts": []}
        check_operations.add_stack_health(check, path, 60, seen)
        stale_events = check_operations.update_outbox(outbox, check)
        if i == 0:
            assert [event["code"] for event in stale_events] == ["stack_health_stale"]
            check_operations.update_outbox(outbox, acknowledge=stale_events[0]["event_id"])
        else:
            assert stale_events == []
        assert "stack_key_unusable" in check["preserve_codes"]
    monkeypatch.setattr(
        stack_health, "verify_stack_keys", lambda *args, **kwargs: {"status": "verified"}
    )
    stack_health.publish(
        path,
        primary,
        second,
        digest,
        rehearsal,
        maximum_rehearsal_age=3600,
        now=1100,
        keyring=keyring,
        require_distinct_device=False,
    )
    recovery = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(recovery, path, 60, 1100)
    resolved = check_operations.update_outbox(outbox, recovery)
    assert {e["transition"] for e in resolved} == {"resolved"}
    assert {e["code"] for e in resolved} == {"stack_health_stale", "stack_key_unusable"}


def test_full_stack_missing_copy_and_integrity_are_distinct(tmp_path, monkeypatch):
    primary, second, directory, keyring, digest, rehearsal = make_env(tmp_path)

    def verify(path, _digest):
        if path == second:
            raise ValueError("sensitive custody path")
        return {"synthetic": "catalog"}

    monkeypatch.setattr(stack_health, "verify_stack", verify)
    result = stack_health.assess(
        primary,
        second,
        digest,
        rehearsal,
        now=1000,
        maximum_rehearsal_age=60,
        keyring=None,
        require_distinct_device=False,
    )
    assert result["integrity"] == "verified"
    assert result["redundancy"] == "failed"
    assert result["key_usability"] == "unavailable"
    assert "sensitive" not in json.dumps(result)
    snapshot = {"status": "healthy", "alerts": []}
    path = directory / "receipt.json"
    store(path, result)
    check_operations.add_stack_health(snapshot, path, 60, 1000)
    assert [a["code"] for a in snapshot["alerts"]] == ["stack_redundancy_failed"]
    monkeypatch.setattr(
        stack_health,
        "verify_stack",
        lambda *args: (_ for _ in ()).throw(ValueError("private keyring")),
    )
    bad = stack_health.assess(
        primary,
        second,
        digest,
        rehearsal,
        now=1000,
        maximum_rehearsal_age=60,
        keyring=keyring,
        require_distinct_device=False,
    )
    assert (bad["integrity"], bad["redundancy"], bad["key_usability"]) == (
        "failed",
        "failed",
        "unavailable",
    )
    assert "private" not in json.dumps(bad)
    for invalid in (
        {**bad, "key_usability": "verified"},
        {**bad, "redundancy": "verified"},
        {**bad, "checked_at_epoch": True},
        {**bad, "version": True},
    ):
        with pytest.raises(ValueError):
            stack_health.validate_receipt(invalid)


def test_full_stack_health_clock_rollback_and_corruption_preserve_last_receipt(
    tmp_path, monkeypatch
):
    primary, second, directory, _keyring, digest, rehearsal = make_env(tmp_path)
    monkeypatch.setattr(stack_health, "verify_stack", lambda *args: {"synthetic": True})
    path = directory / "status.json"
    result = stack_health.publish(
        path,
        primary,
        second,
        digest,
        rehearsal,
        maximum_rehearsal_age=100,
        now=1100,
        require_distinct_device=False,
    )
    original = path.read_bytes()
    with pytest.raises(ValueError, match="clock rollback"):
        stack_health.publish(
            path,
            primary,
            second,
            digest,
            rehearsal,
            maximum_rehearsal_age=100,
            now=1099,
            require_distinct_device=False,
        )
    assert path.read_bytes() == original and stack_health.read_status(path, 1099, 100) is None
    assert result["key_usability"] == "unavailable"
    store(path, {**result, "unexpected": "malformed"})
    assert stack_health.read_status(path, 1100, 100) is None
    with pytest.raises(ValueError, match="Invalid full-stack"):
        stack_health.publish(
            path,
            primary,
            second,
            digest,
            rehearsal,
            maximum_rehearsal_age=100,
            now=1101,
            require_distinct_device=False,
        )


def test_catalog_bound_point_age_and_synthetic_scope(tmp_path, monkeypatch):
    primary, second, directory, keyring, digest, rehearsal = make_env(tmp_path)
    monkeypatch.setattr(stack_health, "verify_stack", lambda *args: {"synthetic": True})
    monkeypatch.setattr(stack_health, "verify_stack_keys", lambda *args, **kwargs: {})
    witness = directory / "point.json"
    store(
        witness,
        {
            "version": 1,
            "catalog_sha256": digest,
            "scope": "synthetic",
            "verified_point_epoch": 1000,
        },
    )
    args = (directory / "status.json", primary, second, digest, rehearsal)
    options = {
        "maximum_rehearsal_age": 3600,
        "now": 87400,
        "keyring": keyring,
        "point_witness": witness,
        "require_distinct_device": False,
    }
    unavailable = stack_health.publish(*args, **options)
    assert unavailable["point_scope"] == "unavailable"
    data = stack_health.publish(*args, **options, allow_synthetic_point=True)
    assert data["point_scope"] == "synthetic" and data["point_age_seconds"] == 86400
    assert digest not in (directory / "status.json").read_text()
    for now, allowed, expected in (
        (87400, False, "stack_point_witness_unavailable"),
        (87400, True, None),
        (87401, True, "stack_point_stale"),
    ):
        snapshot = {"status": "healthy", "alerts": []}
        check_operations.add_stack_health(
            snapshot,
            args[0],
            60,
            now,
            require_point=True,
            allow_synthetic=allowed,
        )
        codes = {item["code"] for item in snapshot["alerts"]}
        assert codes & {"stack_point_stale", "stack_point_witness_unavailable"} == (
            {expected} if expected else set()
        )


@pytest.mark.parametrize(
    "change",
    [
        {"catalog_sha256": "b" * 64},
        {"verified_point_epoch": 1001},
        {"verified_point_epoch": True},
        {"scope": "unknown"},
        {"unexpected": "private"},
    ],
)
def test_invalid_point_witness_is_unavailable(tmp_path, change):
    path = tmp_path / "point.json"
    store(
        path,
        {
            "version": 1,
            "catalog_sha256": "a" * 64,
            "scope": "operator_supplied",
            "verified_point_epoch": 999,
            **change,
        },
    )
    assert stack_health.read_point_witness(path, "a" * 64, 1000) == ("unavailable", None)


def test_required_stack_key_and_point_preserve_known_failure(tmp_path):
    path = tmp_path / "status.json"
    result = {
        "version": 1,
        "checked_at_epoch": 1000,
        "integrity": "verified",
        "redundancy": "verified",
        "rehearsal": "passed",
        "key_usability": "unavailable",
    }
    store(path, result)
    snapshot = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(
        snapshot, path, 60, 1000, require_key=True, require_point=True
    )
    assert {item["code"] for item in snapshot["alerts"]} == {
        "stack_key_check_unavailable",
        "stack_point_witness_unavailable",
    }
    state, _ = check_operations.alert_transitions(
        {"stack_key_unusable": 990, "stack_point_stale": 990}, snapshot, 1000, 900
    )
    assert set(state) == {
        "stack_key_unusable",
        "stack_point_stale",
        "stack_key_check_unavailable",
        "stack_point_witness_unavailable",
    }
    store(
        path,
        {
            **result,
            "version": 2,
            "point_scope": "operator_supplied",
            "point_age_seconds": 10,
            "key_usability": "verified",
        },
    )
    recovered = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(
        recovered, path, 60, 1000, require_key=True, require_point=True
    )
    state, events = check_operations.alert_transitions(state, recovered, 1000, 900)
    assert not state and all(item["transition"] == "resolved" for item in events)


def test_measured_rehearsal_required_does_not_accept_legacy_or_synthetic(tmp_path, monkeypatch):
    primary, second, directory, keyring, digest, rehearsal = make_env(tmp_path)
    monkeypatch.setattr(stack_health, "verify_stack", lambda *args: {"synthetic": True})
    monkeypatch.setattr(stack_health, "verify_stack_keys", lambda *args, **kwargs: {})
    path = directory / "status.json"
    options = {
        "maximum_rehearsal_age": 60,
        "now": 1000,
        "keyring": keyring,
        "require_distinct_device": False,
    }
    args = (path, primary, second, digest, rehearsal)
    stack_health.publish(*args, **options)
    legacy = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(legacy, path, 60, 1000, require_measured_rehearsal=True)
    assert [a["code"] for a in legacy["alerts"]] == ["stack_rehearsal_failed"]
    store(
        rehearsal,
        {
            "version": 2,
            "catalog_sha256": digest,
            "scope": "synthetic",
            "last_verified_epoch": 900,
            "loss_epoch": 950,
            "restored_epoch": 1000,
            "status": "passed",
        },
    )
    unavailable = stack_health.publish(*args, **options, require_measured_rehearsal=True)
    assert unavailable["rehearsal_scope"] == "unavailable"
    verified = stack_health.publish(
        *args, **options, require_measured_rehearsal=True, allow_synthetic_point=True
    )
    assert verified["rehearsal_scope"] == "synthetic" and verified["rehearsal"] == "passed"
    ordinary = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(ordinary, path, 60, 1000, require_measured_rehearsal=True)
    assert [a["code"] for a in ordinary["alerts"]] == ["stack_rehearsal_failed"]
    disposable = {"status": "healthy", "alerts": []}
    check_operations.add_stack_health(
        disposable, path, 60, 1000, require_measured_rehearsal=True, allow_synthetic=True
    )
    assert not disposable["alerts"]
    assert digest not in path.read_text()


@pytest.mark.parametrize("destination", ["witness", "rehearsal", "copy", "keyring", "alias"])
def test_stack_health_refuses_output_over_inputs_or_custody(tmp_path, monkeypatch, destination):
    primary, second, directory, keyring, digest, rehearsal = make_env(tmp_path)
    witness = directory / "point.json"
    store(witness, {"synthetic": "preserve"})
    alias = directory / "alias.json"
    alias.symlink_to(witness)
    candidates = {
        "witness": witness,
        "rehearsal": rehearsal,
        "copy": second / "status.json",
        "keyring": keyring / "status.json",
        "alias": alias,
    }
    before = (witness.read_bytes(), rehearsal.read_bytes())
    monkeypatch.setattr(
        stack_health,
        "verify_stack",
        lambda *args: pytest.fail("unsafe output reached verification"),
    )
    with pytest.raises(ValueError, match="Health output"):
        stack_health.publish(
            candidates[destination],
            primary,
            second,
            digest,
            rehearsal,
            maximum_rehearsal_age=60,
            keyring=keyring,
            point_witness=witness,
        )
    assert (witness.read_bytes(), rehearsal.read_bytes()) == before
    assert alias.is_symlink()
    assert not list(second.iterdir()) and not list(keyring.iterdir())
