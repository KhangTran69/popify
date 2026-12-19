"""Workflows: reconciliation, ambiguity and exhaustion recovery tests."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models import (
    ActionExecution,
    Approval,
    Case,
    ExecutionReconciliation,
    utcnow,
)
from app.services import (
    create_approval as service_create_approval,
)
from app.services import (
    decide_approval,
    execute_approved,
    queue_approval_retry,
    reconcile_approval_execution,
    refresh_approval,
)
from tests.workflows_common import (  # noqa: F401 - shared engine, client and helpers
    TestingSession,
    clean_database,
    client,
    create_approval,
    make_ambiguous_approval,
    run_due,
    sig,
    sign_in,
)


def test_exhausted_failure_is_visible_and_manual_retry_is_idempotent(monkeypatch):
    monkeypatch.setattr(settings, "mock_action_failures", 3)
    monkeypatch.setattr(settings, "max_action_attempts", 3)
    with TestingSession() as db:
        approval = create_approval(
            db,
            "exception",
            "order",
            456,
            "review_delayed_order",
            {"order_number": "#456"},
        )
        decide_approval(db, approval.id, "approved", "operator")
        for _ in range(3):
            run_due(db, approval)
        assert approval.execution_status == "exhausted" and approval.attempts == 3
        from app.services import execute_approved

        execute_approved(db, approval)
        db.commit()
        assert approval.attempts == 3  # Exhaustion requires explicit operator requeue.
        approval.execution_status = "queued"
        run_due(db, approval)
        assert approval.execution_status == "succeeded" and approval.attempts == 4
        assert (
            len(
                db.scalars(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{approval.id}"
                    )
                ).all()
            )
            == 1
        )


def test_ambiguous_action_outcome_blocks_blind_retry(monkeypatch):
    monkeypatch.setattr(settings, "mock_action_ambiguous", True)
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 987, "send_reply", {"draft": "hello"})
        decide_approval(db, approval.id, "approved", "operator")
        run_due(db, approval)
        assert approval.execution_status == "ambiguous" and approval.attempts == 1
        from app.services import execute_approved

        execute_approved(db, approval)
        db.commit()
        assert approval.execution_status == "ambiguous" and approval.attempts == 1


def test_reconciliation_records_operator_assertion_without_rewriting_ambiguous_execution():
    token = sign_in()
    approval_id = make_ambiguous_approval(2101)
    form = {
        "csrf_token": token,
        "outcome": "confirmed_completed",
        "explanation": "Operator checked the synthetic completion ledger.",
        "reference": "SYNTH-LEDGER-2101",
    }
    response = client.post(f"/approvals/{approval_id}/reconcile", data=form, follow_redirects=False)
    assert response.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        reconciliation = db.scalar(
            select(ExecutionReconciliation).where(
                ExecutionReconciliation.approval_id == approval_id
            )
        )
        assert approval.execution_status == "reconciled_completed"
        assert execution.state == "ambiguous" and execution.attempts == 1
        assert reconciliation.actor == "operator"
        assert reconciliation.reference == "SYNTH-LEDGER-2101"
        assert reconciliation.outcome == "confirmed_completed"
    detail = client.get(f"/approvals/{approval_id}")
    assert "Current conclusion · completed" in detail.text
    assert "no provider was queried" in detail.text
    assert "Execution outcome reconciled" in detail.text

    # Repeating the same submission is idempotent; a different assertion cannot overwrite it.
    duplicate = client.post(
        f"/approvals/{approval_id}/reconcile", data=form, follow_redirects=False
    )
    assert duplicate.status_code == 303
    conflict = client.post(
        f"/approvals/{approval_id}/reconcile",
        data={
            **form,
            "outcome": "confirmed_not_executed",
            "reference": "SYNTH-NO-EXEC-2101",
        },
        follow_redirects=False,
    )
    assert conflict.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        rows = db.scalars(
            select(ExecutionReconciliation)
            .where(ExecutionReconciliation.approval_id == approval_id)
            .order_by(ExecutionReconciliation.revision)
        ).all()
        assert len(rows) == 2 and rows[1].outcome == "conflicting_evidence"
        assert rows[1].asserted_outcome == "confirmed_not_executed"
        assert approval.execution_status == "disputed"


def test_confirmed_nonexecution_requires_fresh_pending_approval_and_never_retries_old_revision():
    approval_id = make_ambiguous_approval(2102)
    with TestingSession() as db:
        original = db.get(Approval, approval_id)
        reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "Synthetic review confirms no mock action was recorded.",
            "SYNTH-REVIEW-2102",
            "operator",
            synthetic=True,
        )
        assert original.execution_status == "reconciled_not_executed"
        original_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert original_execution.state == "ambiguous"
        replacement = refresh_approval(db, approval_id, "operator")
        replacement_id = replacement.id
        assert replacement.status == "pending" and replacement.execution_status == "not_started"
        execute_approved(db, original)
        db.commit()
        assert original.execution_status == "reconciled_not_executed"
        assert original_execution.state == "ambiguous"
    with TestingSession() as db:
        replacement = decide_approval(db, replacement_id, "approved", "operator")
        execute_approved(db, replacement)
        db.commit()
        assert replacement.execution_status == "succeeded"
        original_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert original_execution.state == "ambiguous" and original_execution.attempts == 1
        rows, _, _, _ = __import__("app.recovery", fromlist=["recovery_page"]).recovery_page(db)
        assert all(row["record_id"] != approval_id for row in rows)


def test_unknown_reconciliation_keeps_approval_uncertain_and_blocks_recovery_actions():
    token = sign_in()
    approval_id = make_ambiguous_approval(2103)
    response = client.post(
        f"/approvals/{approval_id}/reconcile",
        data={
            "csrf_token": token,
            "outcome": "still_unknown",
            "explanation": "Available synthetic information cannot confirm either outcome.",
            "reference": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.execution_status == "ambiguous"
        rows, _, _, _ = __import__("app.recovery", fromlist=["recovery_page"]).recovery_page(
            db, category="uncertain"
        )
        assert any(row["record_id"] == approval_id for row in rows)
        with pytest.raises(ValueError, match="Only a pending, stale"):
            refresh_approval(db, approval_id, "operator")
    retry_response = client.post(
        f"/approvals/{approval_id}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert retry_response.status_code == 409
    detail = client.get(f"/approvals/{approval_id}")
    assert "Current conclusion · still unknown" in detail.text
    assert "retries and replacement approvals remain blocked" in detail.text


def test_replaced_stale_revision_leaves_actionable_recovery_queue_and_counts():
    sign_in()
    with TestingSession() as db:
        original = create_approval(db, "support", "case", 467, "send_reply", {"draft": "Old draft"})
        original.status = "approved"
        original.execution_status = "evidence_changed"
        db.get(Case, 467).draft = "Updated grounded draft"
        db.flush()
        replacement = refresh_approval(db, original.id, "operator")
        original_id = original.id
        replacement_id = replacement.id
    stale_queue = client.get("/queues/failures?status=stale")
    dashboard = client.get("/")
    assert stale_queue.status_code == 200
    assert f"#{original_id}" not in stale_queue.text
    assert f"#{replacement_id}" not in stale_queue.text
    assert "Stale evidence 0" in dashboard.text
    record = client.get(f"/approvals/{replacement_id}")
    assert f"approval #{original_id}" in record.text
    assert "Approval revision history" in record.text


def test_action_recovery_filters_separate_scheduled_stale_and_uncertain_states():
    sign_in()
    ids = {}
    with TestingSession() as db:
        for offset, state in enumerate(("retryable", "evidence_changed", "ambiguous", "exhausted")):
            approval = create_approval(
                db,
                "exception",
                "order",
                480 + offset,
                "review_delayed_order",
                {},
            )
            approval.status = "approved"
            approval.execution_status = state
            approval.next_attempt_at = (
                utcnow() + timedelta(minutes=4) if state == "retryable" else None
            )
            ids[state] = approval.id
        db.commit()
    for filter_name, expected in (
        ("scheduled", "retryable"),
        ("stale", "evidence_changed"),
        ("uncertain", "ambiguous"),
        ("exhausted", "exhausted"),
    ):
        response = client.get(f"/queues/failures?status={filter_name}")
        assert response.status_code == 200
        assert f"#{ids[expected]} · exception" in response.text
        assert all(
            f"#{record_id} · exception" not in response.text
            for state, record_id in ids.items()
            if state != expected
        )


def test_blocked_approval_links_blocker_and_requeues_after_confirmed_nonexecution():
    sign_in()
    with TestingSession() as db:
        facts = {
            "draft": "Reviewed refund response",
            "category": "refund",
            "confidence": 92,
            "customer_message": "Please review this refund request.",
            "policy": settings.store_policies["refund"],
            "missing_info": "",
        }
        blocker = create_approval(db, "support", "case", 2391, "send_reply", facts)
        decide_approval(db, blocker.id, "approved", "operator")
        execute_approved(db, blocker, mock_outcome="ambiguous")
        db.commit()
        alternate = service_create_approval(
            db,
            "exception",
            "case",
            blocker.subject_id,
            "review_refund_request",
            dict(blocker.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        execute_approved(db, alternate)
        db.commit()
        blocker_id, alternate_id = blocker.id, alternate.id
        assert alternate.execution_status == "blocked_prior_outcome"

    page = client.get(f"/approvals/{alternate_id}")
    assert f"/approvals/{blocker_id}" in page.text
    assert "Blocking approval" in page.text

    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            blocker_id,
            "confirmed_not_executed",
            "The synthetic ledger confirms the earlier mock did not complete.",
            "SYNTH-PRIOR-2391",
            "operator",
            synthetic=True,
        )
        alternate = queue_approval_retry(db, alternate_id, "operator")
        assert alternate.execution_status == "queued"
        execute_approved(db, alternate)
        db.commit()
        assert alternate.execution_status == "succeeded"
        original_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{blocker_id}"
            )
        )
        assert original_execution.state == "ambiguous" and original_execution.attempts == 1


def test_new_evidence_on_replaced_execution_blocks_recovery_and_preserves_completion():
    from app.recovery import recovery_counts, recovery_page

    sign_in()
    original_id = make_ambiguous_approval(2401)
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "The first ledger review found no completed action.",
            "LEDGER-1",
            "operator",
        )
        replacement = refresh_approval(db, original_id, "operator")
        replacement_id = replacement.id
        decide_approval(db, replacement_id, "approved", "operator")
        conflict = reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "New ledger evidence suggests the first action completed.",
            "LEDGER-2",
            "operator",
        )
        assert conflict.outcome == "conflicting_evidence"
        assert recovery_counts(db)["uncertain"] == 1
        rows, _, _, _ = recovery_page(db, category="uncertain")
        assert any(row["record_id"] == original_id for row in rows)
        execute_approved(db, replacement)
        db.commit()
        assert replacement.execution_status == "blocked_prior_outcome"
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "A further review supports the original non-execution conclusion.",
            "LEDGER-3",
            "operator",
        )
        queue_approval_retry(db, replacement_id, "operator")
        execute_approved(db, replacement)
        db.commit()
        assert replacement.execution_status == "succeeded" and replacement.attempts == 1
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "A later independent record again indicates completion.",
            "LEDGER-4",
            "operator",
        )
        assert db.get(Approval, original_id).execution_status == "disputed"
        assert db.get(Approval, replacement_id).execution_status == "succeeded"
        assert recovery_counts(db)["uncertain"] == 1
        execute_approved(db, replacement)
        db.commit()
        assert replacement.execution_status == "succeeded" and replacement.attempts == 1
    page = client.get(f"/approvals/{original_id}?from_recovery=uncertain")
    assert "New evidence about this execution belongs on this original approval" in page.text
    assert "Append reconciliation" in page.text


def test_completed_prior_execution_guidance_does_not_offer_impossible_reconciliation():
    from app.recovery import recovery_page

    sign_in()
    with TestingSession() as db:
        original = create_approval(db, "support", "case", 994, "send_reply", {"draft": "first"})
        decide_approval(db, original.id, "approved", "operator")
        run_due(db, original)
        alternate = Approval(
            kind="exception",
            subject_type="case",
            subject_id=original.subject_id,
            proposed_action="review_refund_request",
            status="approved",
            execution_status="queued",
            supporting_facts={},
        )
        db.add(alternate)
        db.flush()
        execute_approved(db, alternate)
        db.commit()
        original_id, alternate_id = original.id, alternate.id
        assert alternate.execution_status == "blocked_prior_outcome"
        rows, _, _, _ = recovery_page(db, category="blocked")
        item = next(row for row in rows if row["record_id"] == alternate_id)
        assert item["next_action"] == "Inspect the related execution; this revision cannot act"
    page = client.get(f"/approvals/{alternate_id}")
    assert "The related mock action already completed" in page.text
    assert f"/approvals/{original_id}" in page.text
    assert "Review and reconcile the uncertain execution" not in page.text


def test_operator_confirmed_completion_is_not_described_as_unresolved():
    sign_in()
    original_id = make_ambiguous_approval(995)
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "The operator reviewed evidence that the action completed.",
            "CONFIRMED-995",
            "operator",
        )
        original = db.get(Approval, original_id)
        alternate = Approval(
            kind="exception",
            subject_type="case",
            subject_id=original.subject_id,
            proposed_action="review_refund_request",
            status="approved",
            execution_status="queued",
            supporting_facts={},
        )
        db.add(alternate)
        db.flush()
        execute_approved(db, alternate)
        db.commit()
        alternate_id = alternate.id
    page = client.get(f"/approvals/{alternate_id}")
    assert "An operator recorded the related execution as completed" in page.text
    assert "Review and reconcile the uncertain execution" not in page.text


def test_reconciliation_appends_unknown_then_definite_evidence_and_preserves_history():
    approval_id = make_ambiguous_approval(2191)
    with TestingSession() as db:
        first = reconcile_approval_execution(
            db,
            approval_id,
            "still_unknown",
            "The first review cannot establish the provider outcome.",
            "",
            "operator",
            synthetic=True,
        )
        first_id = first.id
        second = reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "A later ledger review confirms no action was completed.",
            "SYNTH-LATER-2191",
            "operator2",
            synthetic=True,
        )
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert second.revision == 2 and second.previous_reconciliation_id == first_id
        assert second.outcome == "confirmed_not_executed"
        assert execution.state == "ambiguous" and execution.attempts == 1
        assert db.get(Approval, approval_id).execution_status == "reconciled_not_executed"
        rows = db.scalars(
            select(ExecutionReconciliation)
            .where(ExecutionReconciliation.approval_id == approval_id)
            .order_by(ExecutionReconciliation.revision)
        ).all()
        assert [(r.revision, r.outcome, r.actor) for r in rows] == [
            (1, "still_unknown", "operator"),
            (2, "confirmed_not_executed", "operator2"),
        ]


def test_conflicting_definite_reconciliation_is_visible_and_can_be_resolved():
    approval_id = make_ambiguous_approval(2192)
    with TestingSession() as db:
        first = reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_completed",
            "First source indicates the action was completed.",
            "SYNTH-COMPLETE-2192",
            "operator",
            synthetic=True,
        )
        conflict = reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "A second source contradicts the first conclusion.",
            "SYNTH-NOEXEC-2192",
            "operator2",
            synthetic=True,
        )
        assert conflict.revision == 2 and conflict.previous_reconciliation_id == first.id
        assert conflict.outcome == "conflicting_evidence"
        assert conflict.asserted_outcome == "confirmed_not_executed"
        assert db.get(Approval, approval_id).execution_status == "disputed"
        resolved = reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "A final reviewed ledger supports the second conclusion.",
            "SYNTH-FINAL-2192",
            "operator3",
            synthetic=True,
        )
        assert resolved.revision == 3 and resolved.previous_reconciliation_id == conflict.id
        assert resolved.outcome == "confirmed_not_executed"
        assert db.get(Approval, approval_id).execution_status == "reconciled_not_executed"
        assert (
            db.scalar(
                select(func.count())
                .select_from(ExecutionReconciliation)
                .where(ExecutionReconciliation.approval_id == approval_id)
            )
            == 3
        )


def test_old_reconciliation_replay_cannot_release_blocked_replacement():
    token = sign_in()
    original_id = make_ambiguous_approval(2501)
    url = f"/approvals/{original_id}/reconcile"
    first = {
        "csrf_token": token,
        "outcome": "confirmed_not_executed",
        "explanation": "The first review found no completed action.",
        "reference": "SYNTH-FIRST-2501",
        "observed_revision": "0",
    }
    assert client.post(url, data=first, follow_redirects=False).status_code == 303
    with TestingSession() as db:
        replacement = refresh_approval(db, original_id, "operator")
        replacement_id = replacement.id
        decide_approval(db, replacement_id, "approved", "operator")

    conflict = {
        **first,
        "outcome": "confirmed_completed",
        "explanation": "A second review found contradictory completion evidence.",
        "reference": "SYNTH-SECOND-2501",
    }
    # Contradictory evidence from a previously opened form remains auditable.
    assert client.post(url, data=conflict, follow_redirects=False).status_code == 303
    assert client.post(url, data=conflict, follow_redirects=False).status_code == 303
    old = client.post(url, data=first, follow_redirects=False)
    assert old.status_code == 409
    assert "already in history" in old.text
    browser_error = client.post(
        url,
        data=first,
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert browser_error.status_code == 409
    assert 'tabindex="-1" data-focus-on-load' in browser_error.text
    assert f'href="/approvals/{original_id}#approval-actions"' in browser_error.text
    assert "Review current approval" in browser_error.text
    fresh = {
        **first,
        "explanation": "Independent review of the conflicting records confirms non-execution.",
        "reference": "SYNTH-THIRD-2501",
    }
    assert client.post(url, data=fresh, follow_redirects=False).status_code == 409

    with TestingSession() as db:
        original = db.get(Approval, original_id)
        assert original.execution_status == "disputed"
        assert (
            db.scalar(
                select(func.count(ExecutionReconciliation.id)).where(
                    ExecutionReconciliation.approval_id == original_id
                )
            )
            == 2
        )
        replacement = db.get(Approval, replacement_id)
        execute_approved(db, replacement, durable=True)
        db.commit()
        assert replacement.execution_status == "blocked_prior_outcome"
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{replacement_id}"
                )
            )
            is None
        )

    page = client.get(f"/approvals/{original_id}")
    assert 'name="observed_revision" value="2"' in page.text
    assert (
        client.post(
            url, data={**fresh, "observed_revision": "2"}, follow_redirects=False
        ).status_code
        == 303
    )
    # Even a fresh form cannot use an identical historical assertion to change state.
    assert (
        client.post(
            url, data={**conflict, "observed_revision": "3"}, follow_redirects=False
        ).status_code
        == 409
    )
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        assert original.execution_status == "reconciled_not_executed"
        queue_approval_retry(db, replacement_id, "operator")
        replacement = db.get(Approval, replacement_id)
        execute_approved(db, replacement, durable=True)
        db.commit()
        assert replacement.execution_status == "succeeded" and replacement.attempts == 1
        assert (
            db.scalar(
                select(func.count(ExecutionReconciliation.id)).where(
                    ExecutionReconciliation.approval_id == original_id
                )
            )
            == 3
        )


def test_reconciliation_correction_preserves_valid_input_without_appending():
    token = sign_in()
    approval_id = make_ambiguous_approval(2701)
    url = f"/approvals/{approval_id}/reconcile"
    explanation = "Synthetic review found no completed action."
    form = {
        "csrf_token": token,
        "outcome": "confirmed_not_executed",
        "explanation": explanation,
        "reference": "",
        "observed_revision": "0",
    }
    response = client.post(url, data=form, headers={"Accept": "text/html"})
    assert response.status_code == 409
    assert "Check your reconciliation" in response.text
    assert 'href="#reconcile-reference"' in response.text
    assert f">{explanation}</textarea>" in response.text
    assert 'value="confirmed_not_executed" selected' in response.text
    assert 'name="observed_revision" value="0"' in response.text
    with TestingSession() as db:
        assert db.get(Approval, approval_id).execution_status == "ambiguous"
        assert db.scalar(select(func.count()).select_from(ExecutionReconciliation)) == 0
    corrected = client.post(
        url, data={**form, "reference": "SYNTH-CORRECTED-2701"}, follow_redirects=False
    )
    assert corrected.status_code == 303
    with TestingSession() as db:
        assert db.get(Approval, approval_id).execution_status == "reconciled_not_executed"
        assert db.scalar(select(func.count()).select_from(ExecutionReconciliation)) == 1


def test_stale_reconciliation_correction_requires_new_review():
    token = sign_in()
    approval_id = make_ambiguous_approval(2702)
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            approval_id,
            "still_unknown",
            "Another operator reviewed the synthetic record.",
            "",
            "operator",
        )
    response = client.post(
        f"/approvals/{approval_id}/reconcile",
        data={
            "csrf_token": token,
            "outcome": "confirmed_completed",
            "explanation": "Unsubmitted synthetic stale explanation.",
            "reference": "",
            "observed_revision": "0",
        },
        headers={"Accept": "text/html"},
    )
    assert response.status_code == 409
    assert "Reconciliation state changed" in response.text
    assert "Unsubmitted synthetic stale explanation." not in response.text
    assert 'name="observed_revision" value="1"' in response.text
    with TestingSession() as db:
        assert db.get(Approval, approval_id).execution_status == "ambiguous"
        assert db.scalar(select(func.count()).select_from(ExecutionReconciliation)) == 1


@pytest.mark.parametrize(
    "damage",
    ["missing_audit", "wrong_approval", "gap", "wrong_state", "wrong_action", "wrong_hash"],
)
def test_inconsistent_nonexecution_cannot_release_another_action(damage):
    from app.models import Audit
    from app.observability import render_metrics
    from app.operations import operational_snapshot
    from app.reconciliation_guard import valid_confirmation
    from app.recovery import recovery_page
    from app.services import prior_terminal_execution

    original_id = make_ambiguous_approval(2871)
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        assertion = reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "Independent synthetic ledger confirmed no execution.",
            "SYNTH-2871",
            "operator",
        )
        assert valid_confirmation(db, original)
        alternate = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        assert prior_terminal_execution(db, alternate) is None
        execution = db.get(ActionExecution, assertion.action_execution_id)
        if damage == "missing_audit":
            event = db.scalar(
                select(Audit).where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == original_id,
                    Audit.event == "execution_outcome_reconciled",
                )
            )
            db.delete(event)
        elif damage == "wrong_approval":
            assertion.approval_id = alternate.id
        elif damage == "gap":
            assertion.revision = 2
        elif damage == "wrong_action":
            execution.proposed_action = "different_action"
        elif damage == "wrong_hash":
            execution.evidence_hash = "f" * 64
        else:
            execution.state = "succeeded"
        db.flush()
        assert not valid_confirmation(db, original)
        snapshot = operational_snapshot(db)
        assert snapshot["queues"]["inconsistent_reconciliations"] == 1
        assert any(
            alert["code"] == "reconciliation_integrity_failed" for alert in snapshot["alerts"]
        )
        assert 'popify_recovery_attention_items{kind="inconsistent_reconciliations"} 1.0' in (
            render_metrics(db)
        )
        assert prior_terminal_execution(db, alternate).id == execution.id
        with pytest.raises(ValueError, match="history is inconsistent"):
            reconcile_approval_execution(
                db,
                original_id,
                "confirmed_completed",
                "Additional synthetic evidence must not repair corrupted history.",
                "SYNTH-2871-NEW",
                "operator",
            )
        with pytest.raises(ValueError, match="assertion is inconsistent"):
            refresh_approval(db, original_id, "operator")
        execute_approved(db, alternate)
        db.flush()
        assert alternate.execution_status == "blocked_prior_outcome"
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert any(row["record_id"] == original_id and row["inconsistent"] for row in rows)
        assert any(row["record_id"] == alternate.id and row["prior_terminal"] for row in rows)
        assert not db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{alternate.id}"
            )
        )
        db.rollback()


def test_contradictory_execution_contract_blocks_first_assertion_and_controls():
    from app.operations import operational_snapshot
    from app.recovery import recovery_page

    token = sign_in()
    approval_id = make_ambiguous_approval(2872)
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        execution.evidence_hash = "f" * 64
        db.commit()
        assert operational_snapshot(db)["queues"]["inconsistent_reconciliations"] == 1
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert any(row["record_id"] == approval_id and row["inconsistent"] for row in rows)
        with pytest.raises(ValueError, match="history is inconsistent"):
            reconcile_approval_execution(
                db,
                approval_id,
                "confirmed_not_executed",
                "Synthetic operator review cannot resolve a contradictory contract.",
                "SYNTH-2872",
                "operator",
            )
        db.rollback()
        assert approval.execution_status == "ambiguous"
        assert db.scalar(select(func.count()).select_from(ExecutionReconciliation)) == 0

    page = client.get(f"/approvals/{approval_id}")
    assert page.status_code == 200
    assert "Saved reconciliation is inconsistent" in page.text
    assert "Append reconciliation" not in page.text
    rejected = client.post(
        f"/approvals/{approval_id}/reconcile",
        data={
            "csrf_token": token,
            "outcome": "confirmed_not_executed",
            "explanation": "Synthetic ledger assertion must not override the saved contract.",
            "reference": "SYNTH-2872",
        },
        follow_redirects=False,
    )
    assert rejected.status_code == 409


@pytest.mark.parametrize("claim", ["ambiguous", "succeeded", "queued"])
def test_missing_execution_blocks_related_and_own_recovery(claim):
    from app.models import Audit
    from app.operations import operational_snapshot
    from app.recovery import recovery_page

    original_id = make_ambiguous_approval(2873)
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{original_id}"
            )
        )
        db.delete(execution)
        original.execution_status = claim
        original.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert operational_snapshot(db)["queues"]["missing_execution_records"] == 1
        alternate = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        execute_approved(db, alternate, durable=True)
        db.commit()
        assert alternate.execution_status == "blocked_prior_outcome"
        assert alternate.attempts == 0
        with pytest.raises(ValueError, match="execution record is missing"):
            queue_approval_retry(db, alternate.id, "operator")
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert any(row["record_id"] == alternate.id and row["prior_terminal"] for row in rows)
        execute_approved(db, original, durable=True)
        db.commit()
        assert original.execution_status == ("ambiguous" if claim == "queued" else claim)
        assert db.scalar(select(func.count()).select_from(ActionExecution)) == 0
        assert db.scalar(
            select(Audit.id).where(
                Audit.entity_id == original_id,
                Audit.entity_type == "approval",
                Audit.event == "action_execution_ambiguous",
            )
        )
        alternate_id = alternate.id

    sign_in()
    page = client.get(f"/approvals/{alternate_id}")
    assert "The related approval has no execution record" in page.text
    assert "Requeue approved action" not in page.text
    original_page = client.get(f"/approvals/{original_id}")
    assert "Execution record missing" in original_page.text


@pytest.mark.parametrize("claim", ["ambiguous", "queued"])
def test_terminal_audit_cannot_be_downgraded_to_retryable(claim):
    from app.operations import operational_snapshot
    from app.recovery import recovery_page

    original_id = make_ambiguous_approval(2874)
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{original_id}"
            )
        )
        execution.state = "retryable"
        original.execution_status = claim
        original.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert operational_snapshot(db)["queues"]["contradictory_execution_records"] == 1
        alternate = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        execute_approved(db, alternate, durable=True)
        db.commit()
        assert alternate.execution_status == "blocked_prior_outcome"
        assert alternate.attempts == 0
        with pytest.raises(ValueError, match="terminal or uncertain outcome"):
            queue_approval_retry(db, alternate.id, "operator")
        execute_approved(db, original, durable=True)
        db.commit()
        assert original.execution_status == ("evidence_changed" if claim == "queued" else claim)
        assert execution.state == "retryable" and execution.attempts == 1
        assert db.scalar(select(func.count()).select_from(ActionExecution)) == 1
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert any(row["record_id"] == original_id and row["inconsistent"] for row in rows)
        assert any(row["record_id"] == alternate.id and row["prior_terminal"] for row in rows)
        if claim == "queued":
            with pytest.raises(ValueError, match="Execution records disagree"):
                refresh_approval(db, original_id, "operator")

    sign_in()
    page = client.get(f"/approvals/{original_id}")
    assert "Persisted outcome inconsistent" in page.text
    assert "Requeue approved action" not in page.text


@pytest.mark.parametrize("row_state", ["retryable", "exhausted"])
def test_unmatched_durable_preparation_blocks_recovery(row_state):
    from app.operations import operational_snapshot

    class Interrupted(BaseException):
        pass

    class LostResult:
        def execute(self, _request):
            raise Interrupted()

    class NeverInvoke:
        def execute(self, _request):
            pytest.fail("An unfinished durable attempt was invoked again")

    with TestingSession() as db:
        original = create_approval(
            db, "support", "case", 2875, "send_reply", {"draft": "Reviewed draft"}
        )
        original_id = original.id
        decide_approval(db, original_id, "approved", "operator")
        with pytest.raises(Interrupted):
            execute_approved(db, original, adapter=LostResult(), durable=True)
        db.rollback()

    with TestingSession() as db:
        original = db.get(Approval, original_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{original_id}"
            )
        )
        assert execution.state == "started" and execution.attempts == 1
        execution.state = row_state
        original.execution_status = "queued"
        original.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert operational_snapshot(db)["queues"]["contradictory_execution_records"] == 1
        alternate = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        execute_approved(db, alternate, adapter=NeverInvoke(), durable=True)
        db.commit()
        assert alternate.execution_status == "blocked_prior_outcome"
        assert alternate.attempts == 0
        execute_approved(db, original, adapter=NeverInvoke(), durable=True)
        db.commit()
        assert original.execution_status == "evidence_changed"
        assert execution.state == row_state and execution.attempts == 1
        with pytest.raises(ValueError, match="Execution records disagree"):
            refresh_approval(db, original_id, "operator")
        db.rollback()
        with pytest.raises(ValueError, match="terminal or uncertain outcome"):
            queue_approval_retry(db, alternate.id, "operator")


def test_missing_latest_assertion_cannot_restore_old_nonexecution_authority():
    from app.models import Audit
    from app.operations import operational_snapshot
    from app.reconciliation_guard import valid_confirmation

    class NeverInvoke:
        def execute(self, _request):
            pytest.fail("Missing reconciliation evidence allowed another action")

    original_id = make_ambiguous_approval(2876)
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        first = reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "Synthetic ledger originally showed no execution.",
            "SYNTH-2876-FIRST",
            "operator",
        )
        assert valid_confirmation(db, original)
        latest = reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "New synthetic evidence contradicts the first assertion.",
            "SYNTH-2876-LATEST",
            "operator",
        )
        assert latest.outcome == "conflicting_evidence"
        db.delete(latest)
        original.execution_status = "reconciled_not_executed"
        db.commit()
        assert db.get(ExecutionReconciliation, first.id) is not None
        assert not valid_confirmation(db, original)
        assert operational_snapshot(db)["queues"]["inconsistent_reconciliations"] == 1
        with pytest.raises(ValueError, match="history is inconsistent"):
            reconcile_approval_execution(
                db,
                original_id,
                "confirmed_not_executed",
                "New synthetic assertion must not hide the missing history.",
                "SYNTH-2876-THIRD",
                "operator",
            )
        with pytest.raises(ValueError, match="assertion is inconsistent"):
            refresh_approval(db, original_id, "operator")
        alternate = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, alternate.id, "approved", "operator")
        execute_approved(db, alternate, adapter=NeverInvoke(), durable=True)
        db.commit()
        assert alternate.execution_status == "blocked_prior_outcome"
        assert alternate.attempts == 0
        assert (
            db.scalar(
                select(func.count(Audit.id)).where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == original_id,
                    Audit.event == "execution_outcome_reconciled",
                )
            )
            == 2
        )


@pytest.mark.parametrize("field", ["action", "evidence_hash"])
def test_retry_outcome_must_match_prepared_action_contract(field):
    from app.models import Audit
    from app.outcome import own_execution_conflict

    class NeverInvoke:
        def execute(self, _request):
            pytest.fail("Mismatched attempt outcome allowed another action")

    with TestingSession() as db:
        original = create_approval(
            db, "support", "case", 2877, "send_reply", {"draft": "Reviewed draft"}
        )
        decide_approval(db, original.id, "approved", "operator")
        execute_approved(db, original, mock_outcome="retryable", durable=True)
        db.commit()
        assert original.execution_status == "retryable"
        assert not own_execution_conflict(db, original)
        result = db.scalar(
            select(Audit).where(
                Audit.entity_type == "approval",
                Audit.entity_id == original.id,
                Audit.event == "action_execution_retryable",
            )
        )
        result.details = {**result.details, field: "contradictory"}
        original.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert own_execution_conflict(db, original)
        with pytest.raises(ValueError, match="Execution records disagree"):
            queue_approval_retry(db, original.id, "operator")
        db.rollback()
        execute_approved(db, original, adapter=NeverInvoke(), durable=True)
        db.commit()
        assert original.execution_status == "evidence_changed"
        assert original.attempts == 1


def test_reconciliation_audit_prevents_downgrade_without_original_outcome_audit():
    from app.models import Audit
    from app.outcome import own_execution_conflict

    original_id = make_ambiguous_approval(2878)
    with TestingSession() as db:
        original = db.get(Approval, original_id)
        assertion = reconcile_approval_execution(
            db,
            original_id,
            "still_unknown",
            "Synthetic evidence remains inconclusive after review.",
            "",
            "operator",
        )
        execution = db.get(ActionExecution, assertion.action_execution_id)
        outcome = db.scalar(
            select(Audit).where(
                Audit.entity_type == "approval",
                Audit.entity_id == original_id,
                Audit.event == "action_execution_ambiguous",
            )
        )
        db.delete(outcome)
        execution.state = "retryable"
        original.execution_status = "queued"
        original.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert own_execution_conflict(db, original)
        execute_approved(db, original, durable=True)
        db.commit()
        assert original.execution_status == "evidence_changed"
        assert execution.attempts == 1 and execution.state == "retryable"


@pytest.mark.parametrize("damage", ["missing", "changed", "duplicate", "completed"])
def test_preparation_rechecked_after_commit_before_adapter(monkeypatch, damage):
    from app.models import Audit
    from app.services import execution as execution_service

    class NeverInvoke:
        def execute(self, _request):
            pytest.fail("Unverified preparation allowed an adapter invocation")

    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 2879, "send_reply", {"draft": "Reviewed draft"}
        )
        approval_id = approval.id
        decide_approval(db, approval_id, "approved", "operator")
        original = execution_service.bound_worker_lock_wait
        calls = 0

        def after_preparation(session):
            nonlocal calls
            calls += 1
            if calls == 2:
                preparation = session.scalar(
                    select(Audit).where(
                        Audit.entity_type == "approval",
                        Audit.entity_id == approval_id,
                        Audit.event == "action_attempt_prepared",
                    )
                )
                assert preparation is not None
                if damage == "missing":
                    session.delete(preparation)
                elif damage == "changed":
                    preparation.details = {**preparation.details, "action": "other"}
                else:
                    session.add(
                        Audit(
                            entity_type="approval",
                            entity_id=approval_id,
                            event=(
                                "action_attempt_prepared"
                                if damage == "duplicate"
                                else "action_execution_retryable"
                            ),
                            correlation_id=preparation.correlation_id,
                            details=dict(preparation.details),
                        )
                    )
                session.commit()
            original(session)

        monkeypatch.setattr(execution_service, "bound_worker_lock_wait", after_preparation)
        execute_approved(db, approval, adapter=NeverInvoke(), durable=True)
        db.commit()
        assert calls == 2
        assert approval.execution_status == "ambiguous" and approval.attempts == 1
        saved = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert saved.state == "ambiguous" and saved.attempts == 1
