import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from scripts import check_operations as monitor
from scripts.relay_alerts import remote_event_bytes


def test_runtime_grant_alert_is_minimized_and_resolves_only_when_verified(tmp_path, monkeypatch):
    engine = create_engine("sqlite://")
    sessions = sessionmaker(engine)
    path = tmp_path / "outbox.json"

    def rejected(connection):
        raise RuntimeError("private role diagnostic")

    monkeypatch.setattr(monitor, "verify_current_runtime_role", rejected)
    with sessions() as db:
        first = {"status": "healthy", "alerts": []}
        monitor.check_runtime_grants(db, first)
    pending = monitor.update_outbox(path, first)
    assert [event["code"] for event in pending] == ["runtime_grants_unverified"]
    assert "private role diagnostic" not in json.dumps(first)
    assert json.loads(remote_event_bytes(pending[0]))["severity"] == "critical"
    monitor.update_outbox(path, acknowledge=pending[0]["event_id"])
    unknown = {"status": "healthy", "alerts": []}
    monitor.preserve_alerts(unknown, ("runtime_grants_unverified",))
    assert monitor.update_outbox(path, unknown) == []
    monkeypatch.setattr(monitor, "verify_current_runtime_role", lambda connection: None)
    with sessions() as db:
        verified = {"status": "healthy", "alerts": []}
        monitor.check_runtime_grants(db, verified)
    events = monitor.update_outbox(path, verified)
    assert [event["transition"] for event in events] == ["resolved"]
    engine.dispose()
