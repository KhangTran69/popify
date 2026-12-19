import json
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
                Case(id=1, message="synthetic", status="exhausted"),
                Case(id=2, message="synthetic disputed source", status="needs_review"),
                Case(id=3, message="synthetic pending source", status="needs_review"),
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
            "execution_record_integrity_failed",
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


def test_invalid_pending_timestamps_do_not_mask_valid_waits_or_resolve_alerts():
    from app.observability import render_metrics
    from scripts.check_operations import alert_transitions
    from scripts.relay_alerts import REMOTE_SEVERITIES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    with Session(engine) as db:
        db.add_all(
            [
                Delivery(
                    webhook_id="future-synthetic",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    status="received",
                    received_at=now + timedelta(hours=1),
                ),
                Delivery(
                    webhook_id="valid-synthetic",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    status="received",
                    received_at=now - timedelta(seconds=180),
                ),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=1,
                    proposed_action="send_reply",
                    status="approved",
                    execution_status="queued",
                    decision_at=None,
                ),
                Case(
                    message="Synthetic future scheduled retry",
                    status="failed",
                    created_at=now - timedelta(hours=1),
                    next_attempt_at=now + timedelta(minutes=5),
                ),
            ]
        )
        db.commit()
        snapshot = operational_snapshot(db)
        queues = snapshot["queues"]
        assert queues["orders"]["due"] == 2
        assert queues["orders"]["invalid_timestamps"] == 1
        assert queues["orders"]["oldest_due_seconds"] >= 180
        assert queues["actions"]["invalid_due_timestamps"] == 1
        assert queues["actions"]["oldest_due_seconds"] is None
        assert queues["support"]["invalid_timestamps"] == 0
        codes = {item["code"] for item in snapshot["alerts"]}
        assert {
            "orders_overdue",
            "orders_invalid_timestamps",
            "actions_invalid_timestamps",
        } <= codes
        assert all(code in REMOTE_SEVERITIES for code in codes)
        state, events = alert_transitions({"actions_overdue": 100}, snapshot, 200, 900)
        assert state["actions_overdue"] == 100
        assert not any(
            e["code"] == "actions_overdue" and e["transition"] == "resolved" for e in events
        )
        assert 'popify_queue_invalid_timestamp_items{queue="actions"} 1.0' in render_metrics(db)
        action = db.query(Approval).one()
        action.decision_at = now
        db.commit()
        corrected = operational_snapshot(db)
        assert corrected["queues"]["actions"]["invalid_timestamps"] == 0
        _, events = alert_transitions(state, corrected, 201, 900)
        assert {"code": "actions_overdue", "transition": "resolved"} in events
    engine.dispose()


def test_review_timing_integrity_preserves_overdue_incident_and_exposes_aggregate(monkeypatch):
    from app.config import settings
    from app.observability import render_metrics
    from scripts.check_operations import alert_transitions
    from scripts.relay_alerts import remote_event_bytes

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    monkeypatch.setattr(settings, "human_review_alert_seconds", 60)
    with Session(engine) as db:
        future = Approval(
            kind="support",
            subject_type="case",
            subject_id=1,
            proposed_action="send_reply",
            status="pending",
            created_at=now + timedelta(hours=1),
        )
        overdue = Approval(
            kind="support",
            subject_type="case",
            subject_id=2,
            proposed_action="send_reply",
            status="pending",
            created_at=now - timedelta(seconds=90),
        )
        db.add_all([future, overdue])
        db.commit()
        snapshot = operational_snapshot(db)
        review = snapshot["queues"]["pending_review"]
        assert review["count"] == 2 and review["invalid_timestamps"] == 1
        assert review["oldest_seconds"] >= 90
        state, events = alert_transitions({}, snapshot, 100, 900)
        assert "human_review_overdue" in state
        for event in events:
            remote_event_bytes({**event, "event_id": "a" * 32, "observed_at_epoch": 100})
        metrics = render_metrics(db)
        assert "popify_human_review_invalid_timestamp_items 1.0" in metrics
        assert "popify_human_review_overdue 1.0" in metrics
        overdue.status = "rejected"
        db.commit()
        snapshot = operational_snapshot(db)
        assert snapshot["queues"]["pending_review"]["oldest_seconds"] is None
        state, events = alert_transitions(state, snapshot, 101, 900)
        assert "human_review_overdue" in state
        assert not any(e["code"] == "human_review_overdue" for e in events)
        future.created_at = now
        db.commit()
        snapshot = operational_snapshot(db)
        _, events = alert_transitions(state, snapshot, 102, 900)
        assert {"code": "human_review_overdue", "transition": "resolved"} in events
        assert {"code": "human_review_invalid_timestamps", "transition": "resolved"} in events
        assert "popify_human_review_invalid_timestamp_items 0.0" in render_metrics(db)
    engine.dispose()


def test_stale_worker_cannot_resolve_previous_failure_without_fresh_poll(tmp_path, monkeypatch):
    from app import operations
    from scripts import check_operations

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = utcnow()
    monkeypatch.setattr(operations, "utcnow", lambda: now)
    monkeypatch.setattr(check_operations.time, "time", lambda: now.timestamp())
    outbox = tmp_path / "outbox"

    with Session(engine) as db:
        db.add(
            Audit(
                entity_type="workflow",
                entity_id=1,
                event="work_failed",
                correlation_id="synthetic",
                created_at=now,
            )
        )
        db.commit()
        opened = check_operations.update_outbox(outbox, operational_snapshot(db))
        assert any(event["code"] == "worker_1_failed" for event in opened)
        for event in opened:
            check_operations.update_outbox(outbox, acknowledge=event["event_id"])

        now += timedelta(seconds=operations.WORKER_STALE_SECONDS + 1)
        stale = operational_snapshot(db)
        events = check_operations.update_outbox(outbox, stale)
        assert stale["workers"][0]["state"] == "stale"
        assert "worker_1_failed" in stale["unconfirmed_alert_codes"]
        assert not any(
            event["code"] == "worker_1_failed" and event["transition"] == "resolved"
            for event in events
        )
        assert any(event["code"] == "worker_1_stale" for event in events)
        for event in events:
            check_operations.update_outbox(outbox, acknowledge=event["event_id"])

        db.add(
            Audit(
                entity_type="workflow",
                entity_id=1,
                event="poll_completed",
                correlation_id="synthetic",
                created_at=now + timedelta(hours=1),
            )
        )
        db.commit()
        invalid = operational_snapshot(db)
        assert invalid["workers"][0]["state"] == "stale"
        assert not check_operations.update_outbox(outbox, invalid)

        db.add(
            Audit(
                entity_type="workflow",
                entity_id=1,
                event="poll_completed",
                correlation_id="synthetic",
                created_at=now,
            )
        )
        db.commit()
        recovered = operational_snapshot(db)
        assert recovered["workers"][0]["state"] == "healthy"
        events = check_operations.update_outbox(outbox, recovered)
        assert {event["code"] for event in events if event["transition"] == "resolved"} == {
            "worker_1_failed",
            "worker_1_stale",
        }
    engine.dispose()


def test_missing_approval_sources_raise_durable_identifier_free_integrity_alert(tmp_path):
    from app.observability import render_metrics
    from scripts.check_operations import update_outbox
    from scripts.relay_alerts import remote_event_bytes
    from scripts.single_store_review import inspect_scope

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    outbox = tmp_path / "outbox"
    code = "approval_subject_integrity_failed"
    with Session(engine) as db:
        approval = Approval(
            kind="support",
            subject_type="case",
            subject_id=98001,
            proposed_action="send_reply",
            supporting_facts={"draft": "private synthetic text"},
        )
        db.add(approval)
        db.commit()
        snapshot = operational_snapshot(db)
        assert snapshot["queues"]["missing_approval_subjects"] == 1
        assert inspect_scope(db)["counts"]["approvals_with_missing_or_invalid_subject"] == 1
        assert 'popify_recovery_attention_items{kind="missing_approval_subjects"} 1.0' in (
            render_metrics(db)
        )
        opened = update_outbox(outbox, snapshot)
        incident = next(event for event in opened if event["code"] == code)
        assert incident["severity"] == "critical" and incident["transition"] == "opened"
        assert json.loads(remote_event_bytes(incident)) == {
            "event_id": incident["event_id"],
            "code": code,
            "severity": "critical",
            "transition": "opened",
            "observed_at_epoch": incident["observed_at_epoch"],
        }
        assert "private synthetic text" not in str(snapshot)
        for event in opened:
            update_outbox(outbox, acknowledge=event["event_id"])
        approval.status = "rejected"
        db.commit()
        assert not any(
            event["code"] == code and event["transition"] == "resolved"
            for event in update_outbox(outbox, operational_snapshot(db))
        )
        # Simulate a verified source restoration in this disposable fixture.
        db.add(Case(id=98001, message="Synthetic restored source"))
        db.commit()
        restored = operational_snapshot(db)
        assert restored["queues"]["missing_approval_subjects"] == 0
        assert any(
            event["code"] == code and event["transition"] == "resolved"
            for event in update_outbox(outbox, restored)
        )
    engine.dispose()


def test_identity_maintenance_observation_and_durable_incident(tmp_path, monkeypatch):
    from app.config import settings
    from app.identity import operator_maintenance
    from app.observability import render_metrics
    from scripts.check_operations import update_outbox

    monkeypatch.setattr(settings, "managed_identity", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    outbox = tmp_path / "outbox.json"
    with Session(engine) as db:
        operator_maintenance(db, action="pause", reason="policy_change", minutes=5, apply=True)
        paused = operational_snapshot(db)
        assert paused["identity_maintenance"]["state"] == "paused"
        assert 0 < paused["identity_maintenance"]["remaining_seconds"] <= 300
        assert 'popify_identity_maintenance_state{state="paused"} 1.0' in render_metrics(db)
        update_outbox(outbox, paused)
        assert any(
            item["code"] == "identity_maintenance_paused" and item["transition"] == "opened"
            for item in update_outbox(outbox)
        )
        # Invalid maintenance history cannot resolve an existing pause incident.
        row = db.query(Audit).filter_by(event="identity_maintenance_paused").one()
        row.details = {"reason": "private synthetic content", "minutes": 5}
        db.commit()
        invalid = operational_snapshot(db)
        assert invalid["identity_maintenance"]["state"] == "unavailable"
        assert "private synthetic content" not in json.dumps(invalid)
        assert 'popify_identity_maintenance_state{state="unavailable"} 1.0' in render_metrics(db)
        assert "popify_identity_maintenance_remaining_seconds" not in render_metrics(db)
        update_outbox(outbox, invalid)
        pending = update_outbox(outbox)
        assert any(item["code"] == "identity_maintenance_invalid" for item in pending)
        assert not any(
            item["code"] == "identity_maintenance_paused" and item["transition"] == "resolved"
            for item in pending
        )
        # Repair only this disposable fixture, then exercise the authorized release.
        row.details = {"reason": "policy_change", "minutes": 5}
        db.commit()
        operator_maintenance(db, action="resume", reason="policy_change", apply=True)
        resumed = operational_snapshot(db)
        assert resumed["identity_maintenance"] == {"state": "available", "remaining_seconds": 0}
        update_outbox(outbox, resumed)
        assert any(
            item["code"] == "identity_maintenance_paused" and item["transition"] == "resolved"
            for item in update_outbox(outbox)
        )
    engine.dispose()
