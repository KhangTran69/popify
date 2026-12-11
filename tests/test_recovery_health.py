import json

import pytest

from scripts import check_operations, recovery_health, relay_alerts


def receipt(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def health_data(**changes):
    return {
        "version": 1,
        "checked_at_epoch": 1000,
        "integrity": "verified",
        "redundancy": "verified",
        "rehearsal": "passed",
        **changes,
    }


def snapshot():
    return {"status": "healthy", "alerts": []}


def test_health_receipt_failure_and_recovery_through_durable_relay(tmp_path, monkeypatch):
    health = tmp_path / "health.json"
    outbox = tmp_path / "outbox.json"
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    receipt(health, health_data(integrity="failed", redundancy="failed", rehearsal="failed"))
    first = snapshot()
    check_operations.add_recovery_health(first, health, 60, 1000)
    assert first["status"] == "attention"
    expected = {"recovery_chain_failed", "recovery_redundancy_failed", "recovery_rehearsal_failed"}
    events = check_operations.update_outbox(outbox, first)
    assert {e["code"] for e in events} == expected
    assert check_operations.update_outbox(outbox, first) == events
    assert all("message" not in json.loads(relay_alerts.remote_event_bytes(e)) for e in events)
    delivered = []
    assert (
        relay_alerts.relay_with_retry(outbox, delivered.append, now=lambda: 1000)["delivered"] == 3
    )
    receipt(health, health_data())
    recovered = snapshot()
    check_operations.add_recovery_health(recovered, health, 60, 1000)
    resolved = check_operations.update_outbox(outbox, recovered)
    assert {e["code"] for e in resolved} == expected
    assert all(e["transition"] == "resolved" for e in resolved)


def test_missing_stale_corrupt_or_future_health_fails_closed(tmp_path):
    path = tmp_path / "health.json"
    for data in (
        None,
        health_data(checked_at_epoch=900),
        health_data(checked_at_epoch=1001),
        health_data(version=True),
        health_data(integrity="failed"),
    ):
        if data is not None:
            receipt(path, data)
        result = snapshot()
        check_operations.add_recovery_health(result, path, 60, 1000)
        assert [e["code"] for e in result["alerts"]] == ["recovery_health_stale"]


def test_health_publish_distinguishes_copy_and_rehearsal_failure(tmp_path, monkeypatch):
    primary, secondary, statusdir = [tmp_path / name for name in ("primary", "secondary", "status")]
    for directory in (primary, secondary, statusdir):
        directory.mkdir(mode=0o700)
    path, rehearsal = statusdir / "health.json", tmp_path / "rehearsal.json"
    digest = "a" * 64
    receipt(
        rehearsal,
        {
            "version": 1,
            "catalog_sha256": digest,
            "completed_at_epoch": 1000,
            "status": "passed",
            "duration_seconds": 4,
        },
    )

    def verify(root, expected):
        assert expected == digest
        if root == secondary:
            raise ValueError("private path or digest")
        return {"synthetic": True}

    monkeypatch.setattr(recovery_health, "verify_set", verify)
    result = recovery_health.publish(
        path,
        primary,
        secondary,
        digest,
        rehearsal,
        maximum_rehearsal_age=60,
        now=1000,
        require_distinct_device=False,
    )
    assert result == health_data(redundancy="failed")
    assert "private" not in path.read_text() and digest not in path.read_text()
    assert recovery_health.read_status(path, 1000, 60)["redundancy"] == "failed"
    assert recovery_health.verify_rehearsal(rehearsal, "b" * 64, 1000, 60) == "unavailable"


@pytest.mark.parametrize(
    "row,code",
    [
        ((False, False, 10), "wal_archive_unavailable"),
        ((True, True, 10), "wal_archive_failed"),
        ((True, False, 901), "wal_archive_stale"),
        ((True, False, 10), None),
    ],
)
def test_wal_archive_alert_projection(row, code):
    from types import SimpleNamespace

    db = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=lambda statement: SimpleNamespace(one=lambda: row),
    )
    result = snapshot()
    check_operations.check_wal_archiver(db, result, 900)
    assert [e["code"] for e in result["alerts"]] == ([code] if code else [])


def test_stale_receipt_does_not_resolve_previous_recovery_failure(tmp_path, monkeypatch):
    health, outbox = tmp_path / "health.json", tmp_path / "outbox.json"
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    receipt(health, health_data(integrity="failed", redundancy="failed"))
    first = snapshot()
    check_operations.add_recovery_health(first, health, 60, 1000)
    opened = check_operations.update_outbox(outbox, first)
    assert len(opened) == 2
    for event in opened:
        check_operations.update_outbox(outbox, acknowledge=event["event_id"])
    stale = snapshot()
    check_operations.add_recovery_health(stale, health, 60, 1100)
    events = check_operations.update_outbox(outbox, stale)
    assert [event["code"] for event in events] == ["recovery_health_stale"]
    assert set(stale["unconfirmed_alert_codes"]) == {
        "recovery_chain_failed",
        "recovery_redundancy_failed",
    }
    receipt(health, health_data(checked_at_epoch=1100))
    recovered = snapshot()
    check_operations.add_recovery_health(recovered, health, 60, 1100)
    resolved = check_operations.update_outbox(outbox, recovered)
    assert {event["code"] for event in resolved if event["transition"] == "resolved"} == {
        "recovery_health_stale",
        "recovery_chain_failed",
        "recovery_redundancy_failed",
    }


def test_retention_hazard_receipt_and_relay_remain_secret_safe(tmp_path, monkeypatch):
    from scripts import recovery_retention

    path, outbox = tmp_path / "retention.json", tmp_path / "outbox.json"
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    receipt(
        path,
        {
            "version": 1,
            "checked_at_epoch": 1000,
            "inventory": "verified",
            "redundancy": "failed",
            "key_review": "referenced",
        },
    )
    first = snapshot()
    check_operations.add_retention_health(first, path, 60, 1000)
    pending = check_operations.update_outbox(outbox, first)
    assert {e["code"] for e in pending} == {
        "retention_redundancy_failed",
        "retention_key_referenced",
    }
    assert check_operations.update_outbox(outbox, first) == pending
    assert all(
        set(json.loads(relay_alerts.remote_event_bytes(e)))
        == {"event_id", "code", "severity", "transition", "observed_at_epoch"}
        for e in pending
    )
    assert (
        relay_alerts.relay_with_retry(outbox, lambda event: None, now=lambda: 1000)["delivered"]
        == 2
    )
    stale = snapshot()
    check_operations.add_retention_health(stale, path, 60, 1100)
    events = check_operations.update_outbox(outbox, stale)
    assert [e["code"] for e in events] == ["retention_health_stale"]
    assert set(stale["unconfirmed_alert_codes"]) == {
        "retention_redundancy_failed",
        "retention_key_referenced",
    }
    assert recovery_retention.read_health(path, 1100, 60) is None
    receipt(
        path,
        {
            "version": 1,
            "checked_at_epoch": 1100,
            "inventory": "verified",
            "redundancy": "verified",
            "key_review": "not_referenced",
        },
    )
    recovered = snapshot()
    check_operations.add_retention_health(recovered, path, 60, 1100)
    events = check_operations.update_outbox(outbox, recovered)
    assert {e["code"] for e in events if e["transition"] == "resolved"} == {
        "retention_health_stale",
        "retention_redundancy_failed",
        "retention_key_referenced",
    }


def test_key_usability_failure_is_not_resolved_by_legacy_or_unavailable_receipt(
    tmp_path, monkeypatch
):
    path, outbox = tmp_path / "health.json", tmp_path / "outbox.json"
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    receipt(path, health_data(version=2, key_usability="failed"))
    first = snapshot()
    check_operations.add_recovery_health(first, path, 60, 1000)
    pending = check_operations.update_outbox(outbox, first)
    assert [event["code"] for event in pending] == ["recovery_key_unusable"]
    assert (
        relay_alerts.relay_with_retry(outbox, lambda event: None, now=lambda: 1000)["delivered"]
        == 1
    )
    for data in (health_data(), health_data(version=2, key_usability="unavailable")):
        receipt(path, data)
        unknown = snapshot()
        check_operations.add_recovery_health(unknown, path, 60, 1000)
        assert check_operations.update_outbox(outbox, unknown) == []
        assert unknown["unconfirmed_alert_codes"] == ["recovery_key_unusable"]
    receipt(path, health_data(version=2, key_usability="verified"))
    recovered = snapshot()
    check_operations.add_recovery_health(recovered, path, 60, 1000)
    assert [event["transition"] for event in check_operations.update_outbox(outbox, recovered)] == [
        "resolved"
    ]


def test_key_check_failure_status_has_no_key_or_path(tmp_path, monkeypatch):
    import subprocess

    root = tmp_path / "primary"
    second = tmp_path / "secondary"
    root.mkdir(mode=0o700)
    second.mkdir(mode=0o700)
    monkeypatch.setattr(recovery_health, "verify_set", lambda *args: {"synthetic": True})

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("private path", 1)

    monkeypatch.setattr(recovery_health, "check_key_usability", fail)
    result = recovery_health.assess(
        root,
        second,
        "a" * 64,
        tmp_path / "absent",
        maximum_rehearsal_age=60,
        now=1000,
        require_distinct_device=False,
        keyring=tmp_path / "private-secret",
    )
    assert result["version"] == 2 and result["key_usability"] == "failed"
    assert "private" not in json.dumps(result)


def test_health_clock_rollback_preserves_receipt(tmp_path, monkeypatch):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    path = tmp_path / "health.json"
    monkeypatch.setattr(recovery_health, "verify_set", lambda *args: {"synthetic": True})
    args = (path, primary, secondary, "a" * 64, tmp_path / "absent")
    options = {"maximum_rehearsal_age": 60, "require_distinct_device": False}
    recovery_health.publish(*args, now=1000, **options)
    original = path.read_bytes()
    with pytest.raises(ValueError, match="clock rollback"):
        recovery_health.publish(*args, now=999, **options)
    assert path.read_bytes() == original
    assert recovery_health.read_status(path, 999, 60) is None
    recovery_health.publish(*args, now=1001, **options)
    assert recovery_health.read_status(path, 1001, 60)["redundancy"] == "verified"


def test_health_does_not_count_same_directory_as_independent_copy(tmp_path, monkeypatch):
    root = tmp_path / "primary"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(recovery_health, "verify_set", lambda *args: {"synthetic": True})
    result = recovery_health.assess(
        root,
        root,
        "a" * 64,
        tmp_path / "absent",
        maximum_rehearsal_age=60,
        now=1000,
        require_distinct_device=False,
    )
    assert result["integrity"] == "verified"
    assert result["redundancy"] == "failed"


def test_health_does_not_publish_during_custody_mutation(tmp_path, monkeypatch):
    from scripts.archive_lifecycle import custody_lock

    primary_parent, secondary_parent, status = [
        tmp_path / name for name in ("first", "second", "status")
    ]
    for directory in (primary_parent, secondary_parent, status):
        directory.mkdir(mode=0o700)
    primary, secondary = primary_parent / "set", secondary_parent / "set"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    path = status / "health.json"
    monkeypatch.setattr(recovery_health, "verify_set", lambda *args: {"synthetic": True})
    args = (path, primary, secondary, "a" * 64, status / "absent")
    options = {"maximum_rehearsal_age": 60, "require_distinct_device": False}
    recovery_health.publish(*args, now=1000, **options)
    original = path.read_bytes()
    with custody_lock(secondary_parent), pytest.raises(BlockingIOError):
        recovery_health.publish(*args, now=1001, **options)
    assert path.read_bytes() == original
    recovery_health.publish(*args, now=1002, **options)
    assert recovery_health.read_status(path, 1002, 60)["redundancy"] == "verified"


def test_required_key_check_distinguishes_legacy_receipt_from_verified(tmp_path):
    path = tmp_path / "health.json"
    receipt(path, health_data())
    initial = snapshot()
    check_operations.add_recovery_health(initial, path, 60, 1000, require_key=True)
    assert [item["code"] for item in initial["alerts"]] == ["recovery_key_check_unavailable"]
    assert "recovery_key_unusable" in initial["preserve_codes"]
    receipt(path, health_data(version=2, key_usability="verified"))
    recovered = snapshot()
    check_operations.add_recovery_health(recovered, path, 60, 1000, require_key=True)
    assert not recovered["alerts"]


@pytest.mark.parametrize(
    "point_age,outage,expected",
    [
        (86400, 14400, "passed"),
        (86401, 14400, "failed"),
        (86400, 14401, "failed"),
    ],
)
def test_measured_rehearsal_enforces_existing_objectives(tmp_path, point_age, outage, expected):
    path = tmp_path / "rehearsal.json"
    loss = 100000
    restored = loss + outage
    receipt(
        path,
        {
            "version": 2,
            "catalog_sha256": "a" * 64,
            "scope": "operator_supplied",
            "last_verified_epoch": loss - point_age,
            "loss_epoch": loss,
            "restored_epoch": restored,
            "status": "passed",
        },
    )
    assert recovery_health.measured_rehearsal(path, "a" * 64, restored, 60) == (
        "operator_supplied",
        expected,
    )
    assert recovery_health.measured_rehearsal(path, "b" * 64, restored, 60) == (
        "unavailable",
        "unavailable",
    )
    assert recovery_health.measured_rehearsal(path, "a" * 64, restored + 61, 60) == (
        "unavailable",
        "unavailable",
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"loss_epoch": 1001},
        {"last_verified_epoch": 1001},
        {"restored_epoch": True},
        {"scope": "synthetic"},
        {"unexpected": "private"},
        {"version": 1},
    ],
)
def test_measured_rehearsal_refuses_invalid_or_unapproved_scope(tmp_path, changes):
    path = tmp_path / "rehearsal.json"
    receipt(
        path,
        {
            "version": 2,
            "catalog_sha256": "a" * 64,
            "scope": "operator_supplied",
            "last_verified_epoch": 900,
            "loss_epoch": 950,
            "restored_epoch": 1000,
            "status": "passed",
            **changes,
        },
    )
    assert recovery_health.measured_rehearsal(path, "a" * 64, 1000, 60) == (
        "unavailable",
        "unavailable",
    )


def test_postgres_required_measured_rehearsal_preserves_scope_and_failure(tmp_path, monkeypatch):
    primary, secondary = tmp_path / "primary", tmp_path / "secondary"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    path, rehearsal = tmp_path / "health.json", tmp_path / "rehearsal.json"
    monkeypatch.setattr(recovery_health, "verify_set", lambda *args: {"synthetic": True})
    digest = "a" * 64
    data = {
        "version": 2,
        "catalog_sha256": digest,
        "scope": "synthetic",
        "last_verified_epoch": 1000,
        "loss_epoch": 1001,
        "restored_epoch": 1002,
        "status": "passed",
    }
    receipt(rehearsal, data)
    args = (path, primary, secondary, digest, rehearsal)
    options = {
        "maximum_rehearsal_age": 60,
        "require_distinct_device": False,
        "require_measured_rehearsal": True,
        "now": 1002,
    }
    missing = recovery_health.publish(*args, **options)
    assert missing["rehearsal_scope"] == "unavailable"
    synthetic = recovery_health.publish(*args, **options, allow_synthetic=True)
    assert synthetic["rehearsal_scope"] == "synthetic" and synthetic["rehearsal"] == "passed"
    ordinary = snapshot()
    check_operations.add_recovery_health(ordinary, path, 60, 1002, require_measured_rehearsal=True)
    assert [item["code"] for item in ordinary["alerts"]] == ["recovery_rehearsal_failed"]
    receipt(rehearsal, {**data, "scope": "operator_supplied"})
    verified = recovery_health.publish(*args, **options)
    assert verified["version"] == 3 and verified["rehearsal"] == "passed"
    recovered = snapshot()
    check_operations.add_recovery_health(recovered, path, 60, 1002, require_measured_rehearsal=True)
    assert not recovered["alerts"]
    assert digest not in path.read_text()


def test_required_postgres_measured_monitor_rejects_legacy_pass(tmp_path):
    path = tmp_path / "health.json"
    receipt(path, health_data())
    observed = snapshot()
    check_operations.add_recovery_health(observed, path, 60, 1000, require_measured_rehearsal=True)
    assert [item["code"] for item in observed["alerts"]] == ["recovery_rehearsal_failed"]


@pytest.mark.parametrize("destination", ["primary", "secondary", "keyring", "rehearsal", "lock"])
def test_health_output_cannot_overlap_recovery_evidence(tmp_path, monkeypatch, destination):
    primary, secondary, keyring = [tmp_path / name for name in ("primary", "secondary", "keyring")]
    for directory in (primary, secondary, keyring):
        directory.mkdir(mode=0o700)
    rehearsal = tmp_path / "rehearsal.json"
    receipt(rehearsal, {"synthetic": "preserve"})
    original = rehearsal.read_bytes()
    candidates = {
        "primary": primary / "status.json",
        "secondary": secondary / "status.json",
        "keyring": keyring / "status.json",
        "rehearsal": rehearsal,
        "lock": tmp_path / ".lifecycle.lock",
    }
    monkeypatch.setattr(
        recovery_health,
        "verify_set",
        lambda *args: pytest.fail("unsafe output reached verification"),
    )
    with pytest.raises(ValueError, match="Health output"):
        recovery_health.publish(
            candidates[destination],
            primary,
            secondary,
            "a" * 64,
            rehearsal,
            maximum_rehearsal_age=60,
            keyring=keyring,
        )
    assert rehearsal.read_bytes() == original
    assert not list(primary.iterdir()) and not list(secondary.iterdir())
    assert not list(keyring.iterdir())


def test_wal_failure_cannot_resolve_stale_custody_without_fresh_success(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    outbox = tmp_path / "outbox.json"
    rows = [(True, False, 901)]
    db = SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=lambda statement: SimpleNamespace(one=lambda: rows[0]),
    )
    sink = []
    for row, expected in (
        ((True, False, 901), [("wal_archive_stale", "opened")]),
        ((True, True, 902), [("wal_archive_failed", "opened")]),
        ((False, False, 10), [("wal_archive_unavailable", "opened")]),
        (
            (True, True, None),
            [("wal_archive_unavailable", "resolved")],
        ),
        (
            (True, False, 1),
            [("wal_archive_failed", "resolved"), ("wal_archive_stale", "resolved")],
        ),
    ):
        rows[0] = row
        observed = snapshot()
        check_operations.check_wal_archiver(db, observed, 900)
        events = check_operations.update_outbox(outbox, observed)
        assert {(e["code"], e["transition"]) for e in events} == set(expected)
        result = relay_alerts.relay_with_retry(outbox, sink.append, now=lambda: 1000)
        assert result["delivered"] == len(expected)
    assert check_operations.update_outbox(outbox) == []
    assert all(relay_alerts.remote_event_bytes(event) for event in sink)


@pytest.mark.parametrize("kind", ["postgres", "stack", "audit", "retention"])
def test_mutable_health_alias_cannot_resolve_incident_or_be_overwritten(
    tmp_path, monkeypatch, kind
):
    import os
    from functools import partial

    from scripts import audit_health, recovery_retention, stack_health

    primary, secondary = tmp_path / "primary", tmp_path / "secondary"
    for directory in (primary, secondary):
        directory.mkdir(mode=0o700)
    path, alias, outbox = [tmp_path / name for name in ("health.json", "alias.json", "outbox")]
    monkeypatch.setattr(check_operations.time, "time", lambda: 1000)
    recovery_options = {
        "maximum_rehearsal_age": 60,
        "now": 1001,
        "require_distinct_device": False,
    }
    args = (path, primary, secondary, "a" * 64, tmp_path / "absent")
    if kind == "postgres":
        failed = health_data(integrity="failed", redundancy="failed")
        healthy = health_data()
        project = check_operations.add_recovery_health
        publish = partial(recovery_health.publish, *args, **recovery_options)
        code, stale = "recovery_chain_failed", "recovery_health_stale"
    elif kind == "stack":
        failed = health_data(integrity="failed", redundancy="failed", key_usability="unavailable")
        healthy = health_data(key_usability="verified")
        project = check_operations.add_stack_health
        publish = partial(stack_health.publish, *args, **recovery_options)
        code, stale = "stack_chain_failed", "stack_health_stale"
    elif kind == "audit":
        failed = {"version": 1, "checked_at_epoch": 1000, "status": "inconsistent"}
        healthy = {**failed, "status": "verified"}
        project = check_operations.add_audit_health
        publish = partial(audit_health.publish, path, lambda: "verified", now=1001)
        code, stale = "audit_integrity_failed", "audit_health_stale"
    else:
        failed = {
            "version": 1,
            "checked_at_epoch": 1000,
            "inventory": "verified",
            "redundancy": "failed",
            "key_review": "not_requested",
        }
        healthy = {**failed, "redundancy": "verified"}
        project = check_operations.add_retention_health
        publish = partial(recovery_retention.publish_health, path, tmp_path / "absent", now=1001)
        code, stale = "retention_redundancy_failed", "retention_health_stale"

    receipt(path, failed)
    first = snapshot()
    project(first, path, 60, 1000)
    assert code in {alert["code"] for alert in first["alerts"]}
    opened = check_operations.update_outbox(outbox, first)
    for event in opened:
        check_operations.update_outbox(outbox, acknowledge=event["event_id"])

    receipt(path, healthy)
    os.link(path, alias)
    before = path.read_bytes()
    observed = snapshot()
    project(observed, path, 60, 1000)
    assert [alert["code"] for alert in observed["alerts"]] == [stale]
    events = check_operations.update_outbox(outbox, observed)
    assert all(event["transition"] != "resolved" for event in events)
    assert code in observed["unconfirmed_alert_codes"]
    with pytest.raises(ValueError, match="one filesystem link"):
        publish()
    assert path.samefile(alias) and path.read_bytes() == before
    alias.unlink()
    recovered = snapshot()
    project(recovered, path, 60, 1000)
    resolved = check_operations.update_outbox(outbox, recovered)
    assert any(event["code"] == code and event["transition"] == "resolved" for event in resolved)


def test_retention_health_refuses_clock_rollback(tmp_path):
    from scripts import recovery_retention

    path = tmp_path / "retention.json"
    inventory = tmp_path / "unavailable.json"
    recovery_retention.publish_health(path, inventory, now=1000)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="clock rollback"):
        recovery_retention.publish_health(path, inventory, now=999)
    assert path.read_bytes() == before
