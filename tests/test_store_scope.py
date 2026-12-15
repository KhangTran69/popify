"""Selected-store inquiry scope and direct triage invariants."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models import ActionExecution, Approval, Audit, Case, Delivery, Order, utcnow
from app.operations import operational_snapshot
from app.recovery import recovery_counts, recovery_page
from app.services import (
    ApprovalEvidenceStale,
    SupportRequestKeyConflict,
    decide_approval,
    execute_approved,
    queue_approval_retry,
    queue_support,
)
from app.services.support import create_support_case, prepare_separate_support_key, process_support
from app.store_scope import SCOPE_EVENT, case_scope_allowed
from app.workers import process_next_support
from scripts.single_store_review import inspect_scope
from tests.workflows_common import TestingSession, client, sign_in


def test_scope_change_preserves_queued_inquiry_and_blocks_replay(monkeypatch):
    monkeypatch.setattr(settings, "shopify_store_domain", "old.myshopify.com")
    with TestingSession() as db:
        old = queue_support(db, "Where is my order?", "#SAME", "x@example.test", "old-key")
        old_id = old.id
        monkeypatch.setattr(settings, "shopify_store_domain", "new.myshopify.com")
        db.add(
            Order(
                shop_domain="new.myshopify.com",
                external_id="new-order",
                order_number="#SAME",
                email="x@example.test",
            )
        )
        db.commit()
        assert not case_scope_allowed(db, old_id)
        assert process_support(db, old).attempts == 0
        with pytest.raises(ValueError, match="scope evidence"):
            create_support_case(db, old.message, old.order_ref, old.customer_email, case=old)
        with pytest.raises(SupportRequestKeyConflict):
            queue_support(db, old.message, old.order_ref, old.customer_email, "old-key")
        with pytest.raises(SupportRequestKeyConflict):
            prepare_separate_support_key(db, "Different inquiry", None, None, "old-key")
        current = queue_support(db, "Where is my order?", "#SAME", "x@example.test", "new-key")
        assert process_next_support(db)["case_id"] == current.id
        assert process_next_support(db) == {"status": "idle"}
        db.refresh(old)
        assert old.status == "queued" and old.order_id is None and old.draft is None
        assert old.attempts == 0
        assert (
            db.scalar(
                select(func.count()).select_from(Approval).where(Approval.subject_id == old_id)
            )
            == 0
        )
        report = inspect_scope(db)
        assert report["support_scope_blocked_cases"] == 1
        snapshot = operational_snapshot(db)
        assert "selected_store_scope_conflict" in {a["code"] for a in snapshot["alerts"]}
        assert "old.myshopify.com" not in json.dumps(report)
        monkeypatch.setattr(settings, "shopify_store_domain", "")
        assert not case_scope_allowed(db, old_id)


def test_scope_change_blocks_review_and_manual_retry_without_discarding_history(monkeypatch):
    monkeypatch.setattr(settings, "shopify_store_domain", "old.myshopify.com")
    with TestingSession() as db:
        pending_case = create_support_case(db, "Where is my order?", None, None)
        approved_case = create_support_case(db, "A synthetic inquiry", None, None)
        pending = db.scalar(select(Approval).where(Approval.subject_id == pending_case.id))
        approved = db.scalar(select(Approval).where(Approval.subject_id == approved_case.id))
        decide_approval(db, approved.id, "approved", "operator")
        monkeypatch.setattr(settings, "shopify_store_domain", "new.myshopify.com")
        with pytest.raises(ApprovalEvidenceStale):
            decide_approval(db, pending.id, "approved", "operator")
        execute_approved(db, approved, durable=True)
        db.commit()
        assert approved.execution_status == "evidence_changed"
        assert db.scalar(select(ActionExecution)) is None
        approved.execution_status = "retryable"
        db.commit()
        with pytest.raises(ValueError, match="scope evidence"):
            queue_approval_retry(db, approved.id, "operator")
        db.rollback()
        assert approved.execution_status == "retryable"
        pending_case.status = "failed"
        db.commit()
        token = sign_in()
        response = client.post(f"/cases/{pending_case.id}/retry", data={"csrf_token": token})
        assert response.status_code == 409


def test_unbound_or_duplicate_scope_evidence_fails_closed_for_explicit_store(monkeypatch):
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    with TestingSession() as db:
        legacy = Case(message="Historical inquiry", status="queued")
        db.add(legacy)
        db.commit()
        assert not case_scope_allowed(db, legacy.id)
        current = queue_support(db, "Current inquiry", None, None)
        assert case_scope_allowed(db, current.id)
        binding = db.scalar(
            select(Audit).where(Audit.event == SCOPE_EVENT, Audit.entity_id == current.id)
        )
        db.add(
            Audit(
                entity_type="case",
                entity_id=current.id,
                correlation_id="synthetic-duplicate",
                event=SCOPE_EVENT,
                details=binding.details,
            )
        )
        db.commit()
        assert not case_scope_allowed(db, current.id)
        assert process_next_support(db) == {"status": "idle"}
        monkeypatch.setattr(settings, "shopify_store_domain", "")
        assert case_scope_allowed(db, legacy.id)
        assert not case_scope_allowed(db, current.id)


def test_direct_triage_does_not_repeat_terminal_or_early_work():
    with TestingSession() as db:
        case = queue_support(db, "Synthetic inquiry", None, None)
        case.next_attempt_at = utcnow() + timedelta(hours=1)
        db.commit()
        assert process_support(db, case).attempts == 0
        case.next_attempt_at = None
        db.commit()
        assert process_support(db, case).status == "needs_review"
        assert process_support(db, case).attempts == 1
        assert db.scalar(select(func.count()).select_from(Approval)) == 1


def test_recovery_workspace_exposes_scope_blocks_without_retry_controls(monkeypatch):
    monkeypatch.setattr(settings, "shopify_store_domain", "old.myshopify.com")
    with TestingSession() as db:
        queued = queue_support(db, "Synthetic queued", None, None)
        failed = queue_support(db, "Synthetic failed", None, None)
        failed.status = "failed"
        failed.attempts = 1
        subject = create_support_case(db, "Synthetic approval", None, None)
        approval = db.scalar(select(Approval).where(Approval.subject_id == subject.id))
        delivery = Delivery(
            webhook_id="synthetic-scope-receipt",
            topic="orders/create",
            shop_domain="old.myshopify.com",
        )
        db.add(delivery)
        db.commit()
        ids = {
            ("case", queued.id),
            ("case", failed.id),
            ("approval", approval.id),
            ("delivery", delivery.id),
        }
        failed_id, approval_id, delivery_id = failed.id, approval.id, delivery.id
        monkeypatch.setattr(settings, "shopify_store_domain", "new.myshopify.com")
        rows, total, _, _ = recovery_page(db, category="blocked")
        assert total == recovery_counts(db)["blocked"] == 4
        assert {(row["source"], row["record_id"]) for row in rows} == ids
        assert all(row["scope_blocked"] and "do not retry" in row["next_action"] for row in rows)
        assert recovery_counts(db)["eligible"] == 0
    sign_in()
    for url, forbidden in (
        (f"/cases/{failed_id}", "Queue triage retry"),
        (f"/deliveries/{delivery_id}", "Queue delivery retry"),
        (f"/approvals/{approval_id}", "Approve mock action"),
    ):
        page = client.get(url)
        assert page.status_code == 200
        assert "Selected-store scope requires review" in page.text
        assert forbidden not in page.text
    assert "Reject" in client.get(f"/approvals/{approval_id}").text


@pytest.mark.parametrize("shop", ["", "demo.myshopify.com"])
def test_missing_approval_subject_is_blocked_but_uncertain_history_is_preserved(monkeypatch, shop):
    monkeypatch.setattr(settings, "shopify_store_domain", shop)
    with TestingSession() as db:
        pending = Approval(
            kind="support",
            subject_type="case",
            subject_id=98001,
            proposed_action="send_reply",
        )
        exhausted = Approval(
            kind="exception",
            subject_type="order",
            subject_id=98002,
            proposed_action="review_delayed_order",
            status="approved",
            execution_status="exhausted",
            attempts=3,
        )
        uncertain = Approval(
            kind="support",
            subject_type="case",
            subject_id=98003,
            proposed_action="send_reply",
            status="approved",
            execution_status="ambiguous",
            attempts=1,
        )
        db.add_all([pending, exhausted, uncertain])
        db.commit()
        pending_id, exhausted_id, uncertain_id = pending.id, exhausted.id, uncertain.id
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert {row["record_id"] for row in rows} == {pending_id, exhausted_id}
        assert all(row["scope_blocked"] for row in rows)
        rows, _, _, _ = recovery_page(db, category="uncertain")
        assert {row["record_id"] for row in rows} == {uncertain_id}
        assert recovery_counts(db)["eligible"] == 0
        with pytest.raises(ValueError, match="outside the selected store"):
            queue_approval_retry(db, exhausted_id, "operator")
        db.rollback()
        assert db.get(Approval, exhausted_id).execution_status == "exhausted"
        assert db.scalar(select(func.count()).select_from(ActionExecution)) == 0

    sign_in()
    for record_id, forbidden in (
        (pending_id, "Approve mock action"),
        (exhausted_id, "Queue action retry"),
    ):
        page = client.get(f"/approvals/{record_id}")
        assert page.status_code == 200
        assert "Selected-store scope requires review" in page.text
        assert forbidden not in page.text
