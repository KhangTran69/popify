"""Synthetic cohort reporting uses persisted evidence, never raw inquiry data."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import ActionExecution, Approval, Audit, Case, Order, utcnow
from scripts.pilot_evidence import summarize_synthetic_orders, summarize_synthetic_support
from tests.workflows_common import TestingSession, client, sig, sign_in


def test_synthetic_evidence_counts_outcomes_and_refuses_missing_evidence(monkeypatch):
    monkeypatch.setenv("POPIFY_CONFIRM_DISPOSABLE", "1")
    monkeypatch.setattr(settings, "llm_mode", "mock")
    token = sign_in()
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    keys = ["pilot-evidence-a", "pilot-evidence-b"]
    for key in keys:
        result = client.post(
            "/support",
            data={"csrf_token": token, "request_key": key, "message": "Private synthetic message"},
            follow_redirects=False,
        )
        assert result.status_code == 303
        assert (
            client.post("/api/n8n/triage-next", headers=headers).json()["status"] == "needs_review"
        )
    with TestingSession() as db:
        approval_ids = list(db.scalars(select(Approval.id).order_by(Approval.id)))
    for approval_id, decision in zip(approval_ids, ["approved", "rejected"], strict=True):
        assert (
            client.post(
                f"/approvals/{approval_id}/decision",
                data={"csrf_token": token, "decision": decision},
                follow_redirects=False,
            ).status_code
            == 303
        )
    assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200
    with TestingSession() as db:
        report = summarize_synthetic_support(db, keys)
        assert report["case_outcomes"]["mock_success"] == 1
        assert report["case_outcomes"]["rejected"] == 1
        assert report["durations_seconds"]["request_to_decision"]["samples"] == 2
        assert "Private synthetic message" not in json.dumps(report)
        assert keys[0] not in json.dumps(report)
        assert report["active_human_handling_time"] == "not measured"
        rejected_approval = db.get(Approval, approval_ids[1])
        stray_execution = ActionExecution(
            idempotency_key=f"approval:{rejected_approval.id}",
            proposed_action=rejected_approval.proposed_action,
            evidence_hash=rejected_approval.evidence_hash,
            state="retryable",
            attempts=1,
        )
        with db.begin_nested() as hypothetical:
            db.add(stray_execution)
            db.flush()
            contradictory = summarize_synthetic_support(db, keys)
            assert contradictory["case_outcomes"]["rejected"] == 0
            assert contradictory["case_outcomes"]["inconsistent"] == 1
            assert contradictory["durations_seconds"]["request_to_decision"]["samples"] == 1
            hypothetical.rollback()
        success_event = db.scalar(select(Audit).where(Audit.event == "action_execution_succeeded"))
        for event_name in ("approval_requested", "approval_approved", "action_execution_succeeded"):
            event = db.scalar(
                select(Audit).where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == approval_ids[0],
                    Audit.event == event_name,
                )
            )
            with db.begin_nested() as hypothetical:
                event.correlation_id = "unrelated-synthetic-lifecycle"
                db.flush()
                mismatched = summarize_synthetic_support(db, keys)
                assert mismatched["case_outcomes"]["inconsistent"] == 1
                assert mismatched["case_outcomes"]["mock_success"] == 0
                assert mismatched["durations_seconds"]["queue_to_mock_success"]["samples"] == 0
                hypothetical.rollback()
        original_time = success_event.created_at
        success_event.created_at -= timedelta(days=1)
        db.commit()
        reversed_time = summarize_synthetic_support(db, keys)
        assert reversed_time["case_outcomes"]["inconsistent"] == 1
        assert reversed_time["case_outcomes"]["mock_success"] == 0
        success_event.created_at = original_time
        db.commit()
        original_details = dict(success_event.details)
        success_event.details = {**original_details, "attempt": 999}
        db.commit()
        wrong_attempt = summarize_synthetic_support(db, keys)
        assert wrong_attempt["case_outcomes"]["inconsistent"] == 1
        assert wrong_attempt["case_outcomes"]["mock_success"] == 0
        success_event.details = original_details
        db.commit()
        db.delete(success_event)
        db.commit()
        broken = summarize_synthetic_support(db, keys)
        assert broken["case_outcomes"]["inconsistent"] == 1
        assert broken["case_outcomes"]["mock_success"] == 0
        assert broken["durations_seconds"]["queue_to_mock_success"]["samples"] == 0
        assert db.scalar(select(Case).where(Case.request_key == keys[0])).status == "resolved_mock"
        with pytest.raises(ValueError, match="incomplete"):
            summarize_synthetic_support(db, [*keys, "missing"])
        with pytest.raises(ValueError, match="unique"):
            summarize_synthetic_support(db, [keys[0], keys[0]])
        monkeypatch.delenv("POPIFY_CONFIRM_DISPOSABLE")
        with pytest.raises(RuntimeError, match="disposable"):
            summarize_synthetic_support(db, keys)


def test_synthetic_order_lifecycle_requires_initial_receipt_and_persisted_success(monkeypatch):
    monkeypatch.setenv("POPIFY_CONFIRM_DISPOSABLE", "1")
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    token = sign_in()
    worker = {"X-N8N-Secret": settings.n8n_webhook_secret}
    now = utcnow()
    raw = json.dumps(
        {
            "id": "private-synthetic-order",
            "created_at": (now - timedelta(hours=settings.order_delay_hours + 1)).isoformat(),
            "updated_at": now.isoformat(),
        }
    ).encode()
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw),
        "X-Shopify-Webhook-Id": "order-pilot-receipt",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
        "X-Shopify-Topic": "orders/create",
    }
    accepted = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
    assert accepted.status_code == 202
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 200
    with TestingSession() as db:
        pending = summarize_synthetic_orders(db, ["order-pilot-receipt"])
        assert pending["receipt_outcomes"]["incomplete"] == 1
        assert pending["case_outcomes"]["incomplete"] == 1
    assert (
        client.post(
            f"/api/n8n/process-delivery/{accepted.json()['delivery_id']}", headers=worker
        ).json()["status"]
        == "processed"
    )
    assert client.post("/api/n8n/delayed-exceptions", headers=worker).status_code == 200
    with TestingSession() as db:
        approval = db.scalar(select(Approval).where(Approval.subject_type == "order"))
        approval_id = approval.id
        report = summarize_synthetic_orders(db, ["order-pilot-receipt"])
        assert report["case_outcomes"]["incomplete"] == 1
    assert (
        client.post(
            f"/approvals/{approval_id}/decision",
            data={"csrf_token": token, "decision": "approved"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert client.post("/api/n8n/delayed-exceptions", headers=worker).status_code == 200
    with TestingSession() as db:
        report = summarize_synthetic_orders(db, ["order-pilot-receipt"])
        assert report["case_outcomes"]["mock_success"] == 1
        assert report["receipt_outcomes"]["processed"] == 1
        assert report["durations_seconds"]["intake_to_processed"]["samples"] == 1
        assert report["durations_seconds"]["intake_to_review_request"]["samples"] == 1
        assert "private-synthetic-order" not in json.dumps(report)
        assert "order-pilot-receipt" not in json.dumps(report)
        assert db.scalar(select(Order)).fulfillment_status == "unfulfilled"
        event = db.scalar(select(Audit).where(Audit.event == "delivery_processed"))
        event.details = {**event.details, "order_id": 999999}
        db.commit()
        invalid = summarize_synthetic_orders(db, ["order-pilot-receipt"])
        assert invalid["receipt_outcomes"]["inconsistent"] == 1
        assert invalid["case_outcomes"]["inconsistent"] == 1
        assert invalid["case_outcomes"]["mock_success"] == 0
