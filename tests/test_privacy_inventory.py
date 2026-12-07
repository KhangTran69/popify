"""Aggregate retention cohorts must keep durable evidence visible."""

import json
import sys
from datetime import timedelta

from sqlalchemy import text

from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    Order,
    utcnow,
)
from scripts import privacy_inventory
from tests.conftest import TestingSession


def test_aged_cohorts_include_only_their_own_recorded_evidence():
    marker = "synthetic-content-never-in-inventory@example.test"
    old = utcnow() - timedelta(days=60)
    with TestingSession() as db:
        order = Order(
            external_id="private-reference", order_number="private-reference", email=marker
        )
        db.add(order)
        db.flush()
        for webhook_id, status, received in (
            ("linked", "processed", old),
            ("dangling", "processed", old),
            ("wrong-correlation", "processed", old),
            ("queued", "received", old),
            ("fresh", "processed", utcnow()),
        ):
            delivery = Delivery(
                webhook_id=webhook_id,
                topic="orders/create",
                shop_domain=order.shop_domain,
                status=status,
                received_at=received,
                payload={"email": marker},
            )
            db.add(delivery)
            db.flush()
            db.add(
                Audit(
                    correlation_id=webhook_id if webhook_id != "wrong-correlation" else "other",
                    entity_type="delivery",
                    entity_id=delivery.id,
                    event="delivery_processed",
                    details={"order_id": order.id if webhook_id != "dangling" else order.id + 1},
                )
            )

        for kind, created in (
            ("no_approval", old),
            ("approval", old),
            ("execution", old),
            ("reconciliation", old),
            ("fresh", utcnow()),
        ):
            case = Case(message=marker, created_at=created)
            db.add(case)
            db.flush()
            # An order can share a case's numerical ID.
            subject_type = "order" if kind == "no_approval" else "case"
            approval = Approval(
                kind="support",
                subject_type=subject_type,
                subject_id=case.id,
                proposed_action="send_reply",
                supporting_facts={"message": marker},
            )
            db.add(approval)
            db.flush()
            if kind in {"execution", "reconciliation"}:
                execution = ActionExecution(
                    idempotency_key=f"approval:{approval.id}", detail=marker
                )
                db.add(execution)
                db.flush()
                if kind == "reconciliation":
                    db.add(
                        ExecutionReconciliation(
                            action_execution_id=execution.id,
                            approval_id=approval.id,
                            outcome="still_unknown",
                            explanation=marker,
                            actor="synthetic-operator",
                            correlation_id="private-reference",
                        )
                    )
                    # Multiple revisions still represent one aged case.
                    db.add(
                        Approval(
                            kind="support",
                            subject_type="case",
                            subject_id=case.id,
                            proposed_action="send_reply",
                            revision=2,
                        )
                    )
        db.commit()

        report = privacy_inventory.inventory(db, 30)
        assert report["aged_evidence"] == {
            "deliveries": {
                "with_recorded_order_link": 1,
                "without_recorded_order_link": 3,
            },
            "support_cases": {
                "with_reconciliation": 1,
                "with_execution_without_reconciliation": 1,
                "with_approval_without_execution_or_reconciliation": 1,
                "without_recorded_approval": 1,
            },
        }
        assert report["records"]["deliveries"] == {"total": 5, "older_than_threshold": 4}
        assert report["records"]["support_cases"] == {"total": 5, "older_than_threshold": 4}
        output = json.dumps(report)
        assert marker not in output and "private-reference" not in output


def test_privacy_inventory_cli_reports_unavailable_snapshot_without_partial_output(
    monkeypatch, capsys
):
    with TestingSession() as db:
        db.execute(text("DROP TABLE deliveries"))
        db.commit()
    monkeypatch.setattr(privacy_inventory, "SessionLocal", TestingSession)
    monkeypatch.setattr(sys, "argv", ["privacy_inventory", "--older-than-days", "30"])

    assert privacy_inventory.run() == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "Privacy inventory unavailable" in captured.err
    assert "SELECT" not in captured.err
