from datetime import timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.models import Approval, Audit, Case, Delivery, utcnow
from app.operations import operational_snapshot


def test_due_scheduled_exhausted_and_uncertain_are_distinct():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    with Session(engine) as db:
        db.add_all(
            [
                Delivery(
                    webhook_id="due",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    status="failed",
                    attempts=1,
                    received_at=now - timedelta(hours=1),
                    next_attempt_at=now - timedelta(seconds=150),
                ),
                Delivery(
                    webhook_id="future",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    status="failed",
                    attempts=1,
                    received_at=now - timedelta(hours=1),
                    next_attempt_at=now + timedelta(minutes=5),
                ),
                Case(message="synthetic", status="exhausted"),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=1,
                    proposed_action="send_reply",
                    status="approved",
                    execution_status="ambiguous",
                ),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=2,
                    proposed_action="send_reply",
                    status="approved",
                    execution_status="disputed",
                ),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=3,
                    proposed_action="send_reply",
                    status="pending",
                ),
                Audit(
                    entity_type="workflow",
                    entity_id=1,
                    event="work_failed",
                    correlation_id="synthetic",
                    details={"reason": "database_lock_timeout", "private": "do not expose"},
                ),
                Audit(
                    entity_type="workflow",
                    entity_id=2,
                    event="poll_completed",
                    correlation_id="synthetic",
                ),
            ]
        )
        db.commit()
        result = operational_snapshot(db)
        orders = result["queues"]["orders"]
        assert orders["queued"] == 2 and orders["due"] == 1 and orders["scheduled"] == 1
        assert 150 <= orders["oldest_due_seconds"] < 160
        assert 290 <= orders["next_scheduled_seconds"] <= 300
        assert result["queues"]["support"]["next_scheduled_seconds"] is None
        assert result["workers"][0]["last_failure_reason"] == "Database lock wait exceeded"
        assert "do not expose" not in str(result)
        assert result["queues"]["support"]["exhausted"] == 1
        assert result["queues"]["uncertain_actions"] == 2
        assert result["queues"]["pending_review"]["count"] == 1
        assert result["observed_at"]
        assert {a["code"] for a in result["alerts"]} == {
            "orders_overdue",
            "support_exhausted",
            "uncertain_actions",
            "worker_1_failed",
            "worker_3_stale",
        }
        assert all(
            w["state"] == "disabled" for w in operational_snapshot(db, preview=True)["workers"]
        )
    engine.dispose()


def test_pending_review_and_persisted_attempt_alerts(monkeypatch):
    from app.config import settings
    from app.models import ActionExecution

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "human_review_alert_seconds", 60)
    with Session(engine) as db:
        db.add(
            Approval(
                kind="support",
                subject_type="case",
                subject_id=4,
                proposed_action="send_reply",
                status="pending",
                created_at=utcnow() - timedelta(seconds=90),
            )
        )
        db.add(ActionExecution(idempotency_key="synthetic-started", state="started", attempts=1))
        db.commit()
        snapshot = operational_snapshot(db)
        assert snapshot["queues"]["started_executions"] == 1
        alerts = {item["code"]: item for item in snapshot["alerts"]}
        assert alerts["started_execution_unresolved"]["severity"] == "critical"
        assert alerts["human_review_overdue"]["severity"] == "warning"
        assert "synthetic-started" not in str(snapshot)
    engine.dispose()


def test_worker_activity_is_one_snapshot_and_future_poll_is_not_healthy():
    from sqlalchemy import event

    from app.operations import workflow_activity

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    with Session(engine) as db:
        for number, name, age in (
            (1, "work_completed", 120),
            (1, "work_failed", 60),
            (1, "poll_completed", 0),
            (2, "poll_completed", -3600),
            (4, "work_failed", 0),
        ):
            db.add(
                Audit(
                    entity_type="workflow",
                    entity_id=number,
                    event=name,
                    correlation_id="synthetic",
                    created_at=now - timedelta(seconds=age),
                )
            )
        db.commit()
        statements = []

        def record(_conn, _cursor, statement, _params, _context, _many):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            workers = workflow_activity(db)
            assert workers[0]["last"].event == "poll_completed"
            assert workers[0]["success"].event == "work_completed"
            assert workers[0]["failure"].event == "work_failed"
            assert workers[0]["recent"]
            assert not workers[1]["recent"]
            assert workers[2]["last"] is None
            assert len(statements) == 1
        finally:
            event.remove(engine, "before_cursor_execute", record)
    engine.dispose()
