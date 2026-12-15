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


def test_privacy_scope_and_aged_work_report_do_not_disclose_or_delete(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    old = utcnow() - timedelta(days=90)
    marker = "private-synthetic-shop.myshopify.com"
    with TestingSession() as db:
        foreign = Order(shop_domain=marker, external_id="foreign", order_number="#FOREIGN")
        db.add(foreign)
        db.flush()
        support = Case(order_id=foreign.id, message="private message", created_at=old)
        db.add(support)
        db.flush()
        db.add_all(
            [
                Delivery(
                    webhook_id="private-webhook",
                    topic="orders/create",
                    shop_domain=marker,
                    received_at=old,
                    payload={"email": "private@example.test"},
                ),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=support.id,
                    proposed_action="send_reply",
                    created_at=old,
                ),
                Approval(
                    kind="exception",
                    subject_type="order",
                    subject_id=foreign.id + 999,
                    proposed_action="review_delayed_order",
                    created_at=old,
                ),
                ActionExecution(idempotency_key="private-execution", created_at=old),
            ]
        )
        db.commit()
        report = privacy_inventory.inventory(db, 30)
        scope = report["single_store_scope"]
        assert scope["status"] == "attention"
        assert scope["counts"] == {
            "orders_outside_selected_store": 1,
            "deliveries_outside_selected_store": 1,
            "cases_linked_outside_selected_store": 1,
            "cases_with_missing_linked_order": 0,
            "approvals_outside_selected_store": 1,
            "approvals_with_missing_or_invalid_subject": 1,
        }
        assert scope["tenant_isolation"] == "not_evaluated"
        assert report["aged_active_work"] == {
            "deliveries": 1,
            "support_cases": 1,
            "approval_snapshots": 2,
            "action_executions": 1,
        }
        assert report["business_deletion_authorized"] is False
        encoded = json.dumps(report)
        assert marker not in encoded and "private-" not in encoded
        assert db.get(Order, foreign.id) is not None
        assert db.get(Case, support.id) is not None


def test_single_store_scope_does_not_certify_empty_database(monkeypatch):
    from app.config import settings
    from scripts.single_store_review import inspect_scope

    monkeypatch.setattr(settings, "shopify_store_domain", "")
    with TestingSession() as db:
        result = inspect_scope(db)
        assert result["selection"] == "demo_default"
        assert result["status"] == "no_observed_scope_conflicts"
        assert result["tenant_isolation"] == result["gate_decision"] == "not_evaluated"


def test_payload_shape_review_reports_legacy_excess_without_rewriting_or_disclosing():
    marker = "synthetic-secret@example.test"
    samples = [
        {},
        {"id": "synthetic", "email": marker},
        {"id": "synthetic", "shipping_address": {"address1": marker}},
        {"email": {"invalid": marker}},
        [marker],
    ]
    with TestingSession() as db:
        for index, payload in enumerate(samples):
            db.add(
                Delivery(
                    webhook_id=f"shape-{index}",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    payload=payload,
                )
            )
            db.add(
                Order(external_id=f"shape-{index}", order_number="#SYNTH", payload=payload)
            )
        db.commit()
        report = privacy_inventory.inventory(db, 30, check_payloads=True)
        expected = {"empty": 1, "minimized": 1, "excluded_fields": 1, "invalid": 2}
        assert report["payload_shape"] == {"deliveries": expected, "orders": expected}
        assert marker not in json.dumps(report)
        assert not report["business_deletion_authorized"]
        assert [row.payload for row in db.query(Delivery).order_by(Delivery.id)] == samples
        assert [row.payload for row in db.query(Order).order_by(Order.id)] == samples


def test_payload_shape_review_refuses_partial_report_at_scope_limit(monkeypatch, capsys):
    with TestingSession() as db:
        db.add(
            Delivery(
                webhook_id="shape-bounded",
                topic="orders/create",
                shop_domain="demo.myshopify.com",
                payload={"id": "synthetic"},
            )
        )
        db.commit()
    monkeypatch.setattr(privacy_inventory, "MAX_PAYLOAD_CHARACTERS", 1)
    monkeypatch.setattr(privacy_inventory, "SessionLocal", TestingSession)
    monkeypatch.setattr(
        sys, "argv", ["privacy_inventory", "--older-than-days", "30", "--check-payloads"]
    )
    assert privacy_inventory.run() == 2
    captured = capsys.readouterr()
    assert not captured.out and "Privacy inventory unavailable" in captured.err
