"""Worker failure reporting must preserve rollback and durable polling."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.models import Audit
from app.operations import operational_snapshot
from app.routes import integrations
from app.workers import run_batch
from tests.conftest import TestingSession, client


class LockTimeout(Exception):
    sqlstate = "55P03"


def lock_error():
    return OperationalError("private query", {}, LockTimeout("private database detail"))


def test_batch_timeout_preserves_completed_work_and_reports_failed_poll():
    calls = 0

    def process(db):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"status": "processed"}
        raise lock_error()

    with TestingSession() as db:
        with pytest.raises(OperationalError):
            run_batch(db, 1, process, 5, "processed")
        events = list(db.scalars(select(Audit).order_by(Audit.id)))
        assert [event.event for event in events] == ["work_completed", "work_failed"]
        assert events[-1].details == {
            "status": "unavailable",
            "reason": "database_lock_timeout",
        }
        assert operational_snapshot(db)["workers"][0]["state"] == "failed"
        run_batch(db, 1, lambda db: {"status": "idle"}, 1, "processed")
        assert operational_snapshot(db)["workers"][0]["state"] == "healthy"


def test_exception_poll_timeout_returns_503_and_recovers(monkeypatch):
    original = integrations.scan_delayed_orders

    def fail(db):
        raise lock_error()

    monkeypatch.setattr(integrations, "scan_delayed_orders", fail)
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    result = client.post("/api/n8n/delayed-exceptions", headers=headers)
    assert result.status_code == 503
    assert "private" not in result.text
    with TestingSession() as db:
        worker = operational_snapshot(db)["workers"][2]
        assert worker["state"] == "failed"
        assert worker["last_failure_reason"] == "Database lock wait exceeded"
    monkeypatch.setattr(integrations, "scan_delayed_orders", original)
    assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200
    with TestingSession() as db:
        assert operational_snapshot(db)["workers"][2]["state"] == "healthy"
