"""Worker failure reporting must preserve rollback and durable polling."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.models import Audit, Case, Delivery, utcnow
from app.operations import operational_snapshot
from app.routes import integrations
from app.services import intake, support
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


@pytest.mark.parametrize("queue", ["orders", "support"])
def test_queue_wait_only_counts_first_durable_attempt_after_database_retry(monkeypatch, queue):
    now = utcnow()
    with TestingSession() as db:
        if queue == "orders":
            record = Delivery(
                webhook_id="synthetic-worker-retry",
                shop_domain="demo.myshopify.com",
                topic="orders/create",
                status="received",
                payload={"id": "synthetic-worker-retry", "created_at": now.isoformat()},
            )
            module, workload = intake, "normalize_order"
        else:
            record = Case(message="Synthetic worker retry", status="queued")
            module, workload = support, "create_support_case"
        db.add(record)
        db.commit()
        samples = []
        monkeypatch.setattr(module, "record_queue_wait", lambda kind, _: samples.append(kind))
        original = getattr(module, workload)

        def fail(*args, **kwargs):
            raise lock_error()

        def process():
            if isinstance(record, Delivery):
                return intake.process_delivery(db, record.id)["status"]
            return support.process_support(db, record).status

        monkeypatch.setattr(module, workload, fail)
        with pytest.raises(OperationalError):
            process()
        assert record.attempts == 0
        assert samples == []

        monkeypatch.setattr(module, workload, original)
        assert process() == ("processed" if queue == "orders" else "needs_review")
        assert record.attempts == 1
        assert samples == [queue]
