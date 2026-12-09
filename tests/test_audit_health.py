import json

import pytest

from scripts import audit_checkpoint, audit_health, check_operations, relay_alerts

KEY = b"a" * 32


def test_checkpoint_command_publishes_only_aggregate_status(tmp_path, monkeypatch, capsys):
    key, baseline, health = [tmp_path / name for name in ("key", "baseline.json", "health.json")]
    key.write_bytes(KEY)
    key.chmod(0o600)
    initial = audit_checkpoint.make_checkpoint(KEY, [(1, "synthetic private evidence")])
    audit_checkpoint.publish(baseline, KEY, initial)
    monkeypatch.setattr(audit_health.time, "time", lambda: 1000)
    monkeypatch.setattr(audit_checkpoint, "capture", lambda *args: initial)
    args = [
        "--key-file",
        str(key),
        "--previous",
        str(baseline),
        "--status-file",
        str(health),
        "--confirm-approved-checkpoint",
    ]
    assert audit_checkpoint.main(args) == 0
    expected = {"version": 1, "checked_at_epoch": 1000, "status": "verified"}
    assert json.loads(health.read_text()) == expected
    assert health.stat().st_mode & 0o777 == 0o600
    assert json.loads(capsys.readouterr().out) == expected
    monkeypatch.setattr(
        audit_checkpoint, "capture", lambda *args: audit_checkpoint.make_checkpoint(KEY, [])
    )
    assert audit_checkpoint.main(args) == 2
    assert audit_health.read_status(health, 1000, 60)["status"] == "inconsistent"
    key.write_bytes(b"invalid")
    assert audit_checkpoint.main(args) == 2
    assert audit_health.read_status(health, 1000, 60)["status"] == "unavailable"
    assert audit_checkpoint.read_checkpoint(baseline, KEY) == initial


def test_inconsistent_alert_survives_unavailable_receipt_until_verified(tmp_path):
    path = tmp_path / "health.json"
    outbox = tmp_path / "outbox.json"
    state = {}
    for status, now, expected in (
        ("inconsistent", 1000, [("audit_integrity_failed", "opened")]),
        ("unavailable", 1001, [("audit_health_stale", "opened")]),
        (
            "verified",
            1002,
            [("audit_health_stale", "resolved"), ("audit_integrity_failed", "resolved")],
        ),
    ):
        audit_health.publish(path, lambda status=status: status, now=now)
        snapshot = {"status": "healthy", "alerts": []}
        check_operations.add_audit_health(snapshot, path, 60, now)
        state, events = check_operations.alert_transitions(state, snapshot, now, 900)
        assert sorted((item["code"], item["transition"]) for item in events) == sorted(expected)
        pending = check_operations.update_outbox(outbox, snapshot)
        for event in pending:
            projected = json.loads(relay_alerts.remote_event_bytes(event))
            assert set(projected) == {
                "event_id",
                "code",
                "severity",
                "transition",
                "observed_at_epoch",
            }
    assert not state


def test_corrupt_stale_future_and_rollback_receipts_fail_closed(tmp_path):
    path = tmp_path / "health.json"
    audit_health.publish(path, lambda: "verified", now=1000)
    assert audit_health.read_status(path, 1061, 60) is None
    assert audit_health.read_status(path, 999, 60) is None
    before = path.read_bytes()
    with pytest.raises(ValueError, match="rollback"):
        audit_health.publish(path, lambda: "verified", now=999)
    assert path.read_bytes() == before
    path.write_text('{"version":1,"version":1}')
    assert audit_health.read_status(path, 1000, 60) is None
    with pytest.raises(ValueError):
        audit_health.publish(path, lambda: "verified", now=1001)
