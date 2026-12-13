"""Workflows: approval evidence, adapter execution and freshness tests."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.action_provider import ActionResult
from app.config import settings
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Order,
    utcnow,
)
from app.services import (
    ApprovalEvidenceStale,
    approval_freshness_comparison,
    approval_freshness_differences,
    as_utc,
    decide_approval,
    execute_approved,
    queue_approval_retry,
    refresh_approval,
)
from app.services import (
    create_approval as service_create_approval,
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


def test_approval_idempotence_and_retry():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 99, "send_reply", {"draft": "hello"})
        first = decide_approval(db, approval.id, "approved", "operator")
        assert first.execution_status == "queued"
        assert db.scalar(select(ActionExecution)) is None
        run_due(db, first)
        assert first.execution_status == "succeeded"
        again = decide_approval(db, approval.id, "approved", "operator")
        assert again.execution_status == "succeeded"
        assert len(db.scalars(select(ActionExecution)).all()) == 1


def test_operator_authentication_required():
    assert client.get("/", follow_redirects=False).status_code == 401


def test_transient_action_failure_and_safe_retry(monkeypatch):
    monkeypatch.setattr(settings, "mock_action_failures", 1)
    with TestingSession() as db:
        approval = create_approval(
            db,
            "exception",
            "order",
            123,
            "review_delayed_order",
            {"order_number": "#123"},
        )
        decide_approval(db, approval.id, "approved", "operator")
        run_due(db, approval)
        assert approval.execution_status == "retryable" and approval.attempts == 1
        execute_approved(db, approval)
        db.commit()
        assert approval.attempts == 1  # Backoff must prevent an early retry.
        run_due(db, approval)
        assert approval.execution_status == "succeeded" and approval.attempts == 2
        rows = db.scalars(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        ).all()
        assert len(rows) == 1 and rows[0].attempts == 2


def test_provider_neutral_adapter_receives_reviewed_action_and_stable_key():
    class RecordingAdapter:
        def __init__(self):
            self.requests = []

        def execute(self, request):
            self.requests.append(request)
            state = "retryable" if len(self.requests) == 1 else "succeeded"
            return ActionResult(state, "safe adapter detail")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        adapter = RecordingAdapter()
        execute_approved(db, approval, adapter=adapter)
        assert approval.execution_status == "retryable"
        first_request = adapter.requests[0]
        assert first_request.idempotency_key == f"approval:{approval.id}"
        assert first_request.action == ("exception", "order", "review_delayed_order")
        assert first_request.subject_id == approval.subject_id
        assert first_request.evidence_hash == approval.evidence_hash
        assert first_request.reviewed_evidence["order_number"] == "#123"
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        execute_approved(db, approval, adapter=adapter)
        rows = db.scalars(select(ActionExecution)).all()
        assert len(rows) == 1 and rows[0].attempts == 2
        assert [request.idempotency_key for request in adapter.requests] == [
            f"approval:{approval.id}",
            f"approval:{approval.id}",
        ]
        assert approval.execution_status == "succeeded"


@pytest.mark.parametrize("adapter_behavior", ["exception", "malformed", "unhashable-state"])
def test_adapter_uncertainty_fails_closed_as_ambiguous(adapter_behavior):
    class UncertainAdapter:
        def execute(self, request):
            if adapter_behavior == "exception":
                raise TimeoutError("sensitive raw transport detail")
            if adapter_behavior == "unhashable-state":
                return ActionResult(["succeeded"], "unsafe state")
            return {"state": "succeeded"}

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=UncertainAdapter())
        execution = db.scalar(select(ActionExecution))
        assert approval.execution_status == "ambiguous"
        assert execution.state == "ambiguous"
        assert "sensitive raw transport detail" not in execution.detail
        assert approval.attempts == 1


def test_pending_approval_does_not_invoke_adapter():
    class RecordingAdapter:
        calls = 0

        def execute(self, request):
            self.calls += 1
            return ActionResult("succeeded", "done")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        adapter = RecordingAdapter()
        with pytest.raises(PermissionError):
            execute_approved(db, approval, adapter=adapter)
        assert adapter.calls == 0


@pytest.mark.parametrize("gate", ["not-due", "stale-evidence", "rejected"])
def test_ineligible_approval_does_not_invoke_adapter(gate):
    class RecordingAdapter:
        calls = 0

        def execute(self, request):
            self.calls += 1
            return ActionResult("succeeded", "done")

    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 124, "send_reply", {"draft": "Reviewed"})
        decision = "rejected" if gate == "rejected" else "approved"
        decide_approval(db, approval.id, decision, "operator")
        adapter = RecordingAdapter()
        if gate == "not-due":
            approval.execution_status = "retryable"
            approval.next_attempt_at = utcnow() + timedelta(minutes=5)
        elif gate == "stale-evidence":
            db.get(Case, 124).draft = "Changed after approval"
            db.flush()
        if gate == "rejected":
            with pytest.raises(PermissionError):
                execute_approved(db, approval, adapter=adapter)
        else:
            execute_approved(db, approval, adapter=adapter)
        assert adapter.calls == 0


@pytest.mark.parametrize(
    "gate",
    [
        "replaced-approval",
        "prior-terminal-execution",
        "duplicate-terminal-execution",
        "unsupported-action",
    ],
)
def test_terminal_and_contract_gates_do_not_invoke_adapter(gate):
    class RecordingAdapter:
        calls = 0

        def execute(self, request):
            self.calls += 1
            return ActionResult("succeeded", "done")

    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 125, "send_reply", {"draft": "Reviewed"})
        decide_approval(db, approval.id, "approved", "operator")
        adapter = RecordingAdapter()

        if gate == "replaced-approval":
            case = db.get(Case, approval.subject_id)
            case.draft = "Changed after review"
            db.flush()
            execute_approved(db, approval, adapter=adapter)
            assert approval.execution_status == "evidence_changed"
            replacement = refresh_approval(db, approval.id, "operator")
            case.draft = "Reviewed"
            db.flush()
            assert replacement.id == approval.replacement_approval_id
            execute_approved(db, approval, adapter=adapter)
            assert approval.execution_status == "superseded"
        elif gate == "prior-terminal-execution":
            execute_approved(db, approval, mock_outcome="ambiguous")
            alternate = Approval(
                kind="exception",
                subject_type="case",
                subject_id=approval.subject_id,
                proposed_action="review_refund_request",
                status="approved",
                execution_status="queued",
                supporting_facts={},
            )
            db.add(alternate)
            db.flush()
            execute_approved(db, alternate, adapter=adapter)
            assert alternate.execution_status == "blocked_prior_outcome"
        elif gate == "duplicate-terminal-execution":
            execute_approved(db, approval, mock_outcome="succeeded")
            execute_approved(db, approval, adapter=adapter)
            assert approval.execution_status == "succeeded"
            assert approval.attempts == 1
        else:
            approval.proposed_action = "unsupported_action"
            approval.execution_status = "queued"
            approval.evidence_hash = None
            db.flush()
            execute_approved(db, approval, adapter=adapter)
            assert approval.execution_status == "invalid_action"

        assert adapter.calls == 0


def test_mock_action_adapter_contract_does_not_call_outbound_http(monkeypatch):
    calls = []

    def forbidden_post(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("action adapter attempted outbound HTTP")

    monkeypatch.setattr("app.integrations.httpx.post", forbidden_post)
    monkeypatch.setattr("app.routes.demo.httpx.post", forbidden_post)
    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval)
        assert approval.execution_status == "succeeded"
        assert calls == []


def test_unapproved_action_cannot_execute():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 777, "send_reply", {"draft": "hello"})
        assert approval.status == "pending" and approval.execution_status == "not_started"
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{approval.id}"
                )
            )
            is None
        )


def test_execution_is_bound_to_reviewed_action_and_evidence():
    with TestingSession() as db:
        approval = create_approval(
            db,
            "support",
            "case",
            44,
            "send_reply",
            {"draft": "Reviewed draft", "policy": settings.store_policies["other"]},
        )
        decide_approval(db, approval.id, "approved", "operator")
        reviewed_hash = approval.evidence_hash
        run_due(db, approval)
        execution = db.scalar(select(ActionExecution))
        assert execution.proposed_action == "send_reply"
        assert execution.evidence_hash == reviewed_hash
        assert approval.execution_status == "succeeded"


def test_terminal_execution_contract_mismatch_is_not_reported_as_success():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 441, "send_reply", {"draft": "Reviewed"})
        decide_approval(db, approval.id, "approved", "operator")
        run_due(db, approval)
        execution = db.scalar(select(ActionExecution))
        attempts = execution.attempts
        execution.proposed_action = "different_action"
        db.commit()
        execute_approved(db, approval)
        db.commit()
        assert approval.execution_status == "evidence_changed"
        assert execution.attempts == attempts
        with pytest.raises(ValueError, match="inspect its outcome"):
            refresh_approval(db, approval.id, "operator")


def test_changed_evidence_blocks_execution_before_mock_action():
    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 45, "send_reply", {"draft": "Reviewed draft"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        approval.supporting_facts = {"draft": "Changed after approval"}
        db.commit()
        run_due(db, approval)
        assert approval.execution_status == "evidence_changed"
        assert "changed after the operator decision" in approval.failure_detail
        assert db.scalar(select(ActionExecution)) is None


def test_changed_evidence_is_reported_as_a_worker_failure():

    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 450, "send_reply", {"draft": "Reviewed draft"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        approval.supporting_facts = {"draft": "Changed after approval"}
        db.commit()
    response = client.post(
        "/api/n8n/delayed-exceptions",
        headers={"X-N8N-Secret": settings.n8n_webhook_secret},
    )
    assert response.status_code == 200
    assert response.json()["action_outcomes"]["evidence_changed"] == 1
    with TestingSession() as db:
        assert db.scalar(
            select(Audit).where(
                Audit.entity_type == "workflow",
                Audit.entity_id == 3,
                Audit.event == "work_failed",
            )
        )


def test_changed_pending_evidence_requires_fresh_approval():
    token = sign_in()
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 46, "send_reply", {"draft": "Original"})
        approval.supporting_facts = {"draft": "Changed"}
        db.commit()
        approval_id = approval.id
    response = client.post(
        f"/approvals/{approval_id}/decision",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert response.status_code == 409
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.status == "pending"
        assert approval.execution_status == "not_started"


def test_order_financial_state_change_invalidates_support_approval():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 462, "send_reply", {"draft": "Reviewed"})
        case = db.get(Case, 462)
        db.get(Order, case.order_id).financial_status = "refunded"
        db.flush()
        assert any(
            "Order financial status changed" in message
            for message in approval_freshness_differences(db, approval)
        )
        with pytest.raises(ApprovalEvidenceStale):
            decide_approval(db, approval.id, "approved", "operator")


def test_stale_pending_approval_can_be_replaced_without_rewriting_history():
    with TestingSession() as db:
        original = create_approval(
            db, "support", "case", 460, "send_reply", {"draft": "Original reviewed draft"}
        )
        original_hash = original.evidence_hash
        original_facts = dict(original.supporting_facts)
        case = db.get(Case, 460)
        case.draft = "Current grounded response"
        db.flush()
        assert original.evidence_hash == original_hash
        assert original.evidence_hash == original_hash  # Hash is intact; source is stale.
        assert "Draft changed since review." in approval_freshness_differences(db, original)
        replacement = refresh_approval(db, original.id, "operator")
        assert replacement.id != original.id
        assert replacement.revision == 2 and replacement.status == "pending"
        assert original.status == "superseded"
        assert original.replacement_approval_id == replacement.id
        assert original.supporting_facts == original_facts
        assert original.evidence_hash == original_hash
        assert replacement.supporting_facts["draft"] == case.draft
        assert refresh_approval(db, original.id, "operator").id == replacement.id


def test_replacement_revision_increments_when_reviewed_action_changes():
    with TestingSession() as db:
        original = create_approval(
            db,
            "exception",
            "case",
            469,
            "review_refund_request",
            {"category": "refund", "policy": settings.store_policies["refund"]},
        )
        case = db.get(Case, 469)
        case.category = "cancellation"
        case.draft = "Updated cancellation response"
        db.flush()
        replacement = refresh_approval(db, original.id, "operator")
        assert replacement.proposed_action == "review_cancellation_request"
        assert replacement.revision == 2
        assert original.replacement_approval_id == replacement.id


def test_approved_stale_evidence_is_blocked_and_preserves_attempt_history(monkeypatch):
    monkeypatch.setattr(settings, "mock_action_failures", 1)
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 461, "send_reply", {"draft": "Reviewed"})
        decide_approval(db, approval.id, "approved", "operator")
        decision_at = approval.decision_at
        actor = approval.actor
        run_due(db, approval)
        assert approval.execution_status == "retryable" and approval.attempts == 1
        db.get(Case, 461).message = "A materially different current request"
        db.commit()
        run_due(db, approval)
        assert approval.execution_status == "evidence_changed"
        prior_execution = db.scalar(select(ActionExecution))
        assert prior_execution and prior_execution.attempts == 1
        replacement = refresh_approval(db, approval.id, "operator")
        assert replacement.status == "pending" and replacement.revision == 2
        assert approval.status == "approved" and as_utc(approval.decision_at) == as_utc(decision_at)
        assert approval.actor == actor and approval.attempts == 1
        assert db.get(ActionExecution, prior_execution.id).attempts == 1


def test_legacy_approval_can_be_replaced_without_rewriting_its_decision():
    with TestingSession() as db:
        order = Order(
            shop_domain="legacy.test",
            external_id="legacy-approval-order",
            order_number="#LEGACY",
            email="legacy@example.test",
            currency="USD",
            total="20.00",
            fulfillment_status="unfulfilled",
            financial_status="paid",
            created_at=utcnow() - timedelta(days=2),
            source_updated_at=utcnow(),
            payload={},
        )
        db.add(order)
        db.flush()
        case = Case(
            order_id=order.id,
            order_ref=order.order_number,
            customer_email=order.email,
            message="Legacy historical request",
            category="order_status",
            confidence=80,
            draft="Legacy historical draft",
            status="needs_review",
        )
        db.add(case)
        db.flush()
        legacy = Approval(
            kind="support",
            subject_type="case",
            subject_id=case.id,
            proposed_action="send_reply",
            supporting_facts={"draft": "Legacy historical draft"},
            evidence_hash=None,
            status="approved",
            actor="legacy-operator",
            decision_at=utcnow(),
            execution_status="evidence_changed",
            attempts=2,
        )
        db.add(legacy)
        db.flush()
        previous_decision_at = legacy.decision_at
        previous_facts = dict(legacy.supporting_facts)
        replacement = refresh_approval(db, legacy.id, "operator")
        assert replacement.revision == 2 and replacement.status == "pending"
        assert replacement.evidence_hash
        assert legacy.status == "approved" and legacy.actor == "legacy-operator"
        assert as_utc(legacy.decision_at) == as_utc(previous_decision_at)
        assert legacy.attempts == 2 and legacy.supporting_facts == previous_facts


def test_approval_freshness_detects_subsecond_source_timestamp_change():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 466, "send_reply", {"draft": "Reviewed"})
        case = db.get(Case, 466)
        order = db.get(Order, case.order_id)
        order.source_updated_at = order.source_updated_at + timedelta(microseconds=1)
        db.flush()
        assert any(
            "Order source updated at changed" in item
            for item in approval_freshness_differences(db, approval)
        )


def test_preview_approval_persists_local_mock_result_without_workflow(monkeypatch):
    token = sign_in()
    monkeypatch.setattr(settings, "preview_mode", True)
    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 468, "send_reply", {"draft": "Preview draft"}
        )
        approval_id = approval.id
        db.commit()
    response = client.post(
        f"/approvals/{approval_id}/decision",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert approval.status == "approved"
        assert approval.execution_status == "succeeded"
        assert execution and execution.state == "succeeded" and execution.attempts == 1
    detail = client.get(response.headers["location"])
    assert "Mock action completed" in detail.text
    monkeypatch.setattr(settings, "preview_mode", False)


def test_unregistered_action_contract_is_blocked():
    with TestingSession() as db:
        approval = create_approval(db, "support", "case", 47, "delete_order", {"reason": "invalid"})
        decide_approval(db, approval.id, "approved", "operator")
        run_due(db, approval)
        assert approval.execution_status == "invalid_action"
        assert db.scalar(select(ActionExecution)) is None


def test_unauthorized_operator_cannot_approve():
    assert (
        client.post(
            "/approvals/1/decision",
            data={"decision": "approved", "csrf_token": "x"},
            follow_redirects=False,
        ).status_code
        == 401
    )


def test_executor_rejects_unapproved_and_rejected_records():
    for state in ("pending", "rejected"):
        with TestingSession() as db:
            a = create_approval(
                db, "support", "case", 1 if state == "pending" else 2, "send_reply", {}
            )
            a.status = state
            db.commit()
            with pytest.raises(PermissionError):
                execute_approved(db, a)
            assert db.scalar(select(ActionExecution)) is None


def test_freshness_comparison_shows_reviewed_and_current_draft_values():
    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 991, "send_reply", {"draft": "Original reply"}
        )
        case = db.get(Case, 991)
        case.draft = "Updated reply with current policy"
        db.flush()
        comparison = next(
            item for item in approval_freshness_comparison(db, approval) if item["field"] == "Draft"
        )
        assert comparison["reviewed"] == "Original reply"
        assert comparison["current"] == "Updated reply with current policy"


def test_replaced_approval_cannot_execute_even_if_original_evidence_returns():
    with TestingSession() as db:
        original = create_approval(db, "support", "case", 992, "send_reply", {"draft": "Original"})
        original.status = "approved"
        original.execution_status = "evidence_changed"
        case = db.get(Case, original.subject_id)
        case.draft = "Changed after review"
        db.flush()
        replacement = refresh_approval(db, original.id, "operator")
        case.draft = "Original"
        db.flush()
        with pytest.raises(ValueError, match="replaced"):
            queue_approval_retry(db, original.id, "operator")
        execute_approved(db, original)
        db.commit()
        assert original.replacement_approval_id == replacement.id
        assert original.execution_status == "superseded"
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{original.id}"
                )
            )
            is None
        )


def test_terminal_execution_blocks_different_approval_kind_for_same_case():
    with TestingSession() as db:
        original = create_approval(
            db,
            "support",
            "case",
            993,
            "send_reply",
            {
                "draft": "first",
                "category": "refund",
            },
        )
        decide_approval(db, original.id, "approved", "operator")
        execute_approved(db, original, mock_outcome="ambiguous")
        case = db.get(Case, original.subject_id)
        alternate = Approval(
            kind="exception",
            subject_type="case",
            subject_id=case.id,
            proposed_action="review_refund_request",
            status="approved",
            execution_status="queued",
            supporting_facts={},
        )
        db.add(alternate)
        db.flush()
        execute_approved(db, alternate)
        db.commit()
        assert alternate.execution_status == "blocked_prior_outcome"
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{alternate.id}"
                )
            )
            is None
        )


def test_terminal_execution_on_prior_revision_blocks_new_revision():
    with TestingSession() as db:
        original = create_approval(db, "support", "case", 990, "send_reply", {"draft": "first"})
        decide_approval(db, original.id, "approved", "operator")
        execute_approved(db, original, mock_outcome="ambiguous")
        db.commit()
        replacement = service_create_approval(
            db,
            original.kind,
            original.subject_type,
            original.subject_id,
            original.proposed_action,
            dict(original.supporting_facts),
            revision=2,
        )
        decide_approval(db, replacement.id, "approved", "operator")
        execute_approved(db, replacement)
        db.commit()
        assert replacement.execution_status == "blocked_prior_outcome"
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{replacement.id}"
                )
            )
            is None
        )


def test_exhausted_action_recovers_through_authenticated_route_and_worker():
    token = sign_in()
    with TestingSession() as db:
        a = create_approval(db, "exception", "order", 99, "review_delayed_order", {})
        a.status = "approved"
        a.execution_status = "exhausted"
        a.attempts = 3
        db.add(ActionExecution(idempotency_key=f"approval:{a.id}", state="exhausted", attempts=3))
        db.commit()
        aid = a.id
    response = client.post(
        f"/approvals/{aid}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    for _ in range(2):
        assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200
    with TestingSession() as db:
        a = db.get(Approval, aid)
        executions = db.scalars(select(ActionExecution)).all()
        assert a.execution_status == "succeeded" and a.attempts == 4
        assert len(executions) == 1 and executions[0].attempts == 4


def test_ambiguous_action_cannot_be_manually_requeued():
    token = sign_in()
    with TestingSession() as db:
        a = create_approval(db, "exception", "order", 99, "review_delayed_order", {})
        a.status = "approved"
        a.execution_status = "ambiguous"
        a.attempts = 1
        db.commit()
        aid = a.id
    response = client.post(
        f"/approvals/{aid}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 409
    with TestingSession() as db:
        assert db.get(Approval, aid).execution_status == "ambiguous"


def test_inconsistent_terminal_outcomes_are_visible_and_not_counted_as_success():
    from app.recovery import recovery_counts, recovery_page

    sign_in()
    with TestingSession() as db:
        order = Order(external_id="inconsistent-outcomes", order_number="#INCONSISTENT", payload={})
        db.add(order)
        db.flush()
        missing = Approval(
            kind="support",
            subject_type="order",
            subject_id=order.id,
            proposed_action="missing_execution",
            status="approved",
            execution_status="succeeded",
        )
        rejected = Approval(
            kind="support",
            subject_type="order",
            subject_id=order.id,
            proposed_action="rejected_execution",
            status="rejected",
            execution_status="not_started",
        )
        completed = Approval(
            kind="support",
            subject_type="order",
            subject_id=order.id,
            proposed_action="confirmed_execution",
            status="approved",
            execution_status="succeeded",
        )
        db.add_all([missing, rejected, completed])
        db.flush()
        missing.replacement_approval_id = completed.id
        db.add_all(
            [
                ActionExecution(
                    idempotency_key=f"approval:{rejected.id}", state="succeeded", attempts=1
                ),
                ActionExecution(
                    idempotency_key=f"approval:{completed.id}", state="succeeded", attempts=1
                ),
            ]
        )
        db.commit()
        missing_id, rejected_id = missing.id, rejected.id
        assert recovery_counts(db)["blocked"] == 2
        rows, _, _, _ = recovery_page(db, category="blocked")
        assert {row["record_id"] for row in rows} == {missing_id, rejected_id}
        assert all(row["inconsistent"] for row in rows)
        assert all("Investigate conflicting" in row["next_action"] for row in rows)

    dashboard = client.get("/").text
    assert "Mock actions completed</span><strong>1</strong>" in dashboard
    for approval_id in (missing_id, rejected_id):
        detail = client.get(f"/approvals/{approval_id}").text
        assert "Persisted outcome inconsistent" in detail
        assert "Inspect saved history" in detail


def test_preview_settings_ignore_dotenv_and_integration_environment(monkeypatch):
    import os

    from app.config import load_settings

    monkeypatch.setenv("POPIFY_PREVIEW_MODE", "1")
    monkeypatch.setenv("DATABASE_URL", "sqlite:////tmp/popify-isolated.db")
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-used")
    monkeypatch.setenv("SHOPIFY_ADMIN_TOKEN", "must-not-be-used")
    monkeypatch.setenv("N8N_BASE_URL", "http://127.0.0.1:5678")
    preview = load_settings()
    assert preview.preview_mode is True
    assert preview.llm_mode == "mock" and preview.openai_api_key == ""
    assert preview.shopify_admin_token == "" and preview.n8n_base_url == ""
    assert preview.database_url == os.environ["DATABASE_URL"]


def test_adapter_retry_budget_is_enforced_outside_adapter(monkeypatch):
    monkeypatch.setattr(settings, "max_action_attempts", 2)

    class AlwaysRetry:
        calls = 0

        def execute(self, request):
            self.calls += 1
            return ActionResult("retryable", "Synthetic definite non-execution")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        adapter = AlwaysRetry()
        execute_approved(db, approval, adapter=adapter)
        assert approval.execution_status == "retryable"
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        execute_approved(db, approval, adapter=adapter)
        assert approval.execution_status == "exhausted"
        assert approval.next_attempt_at is None
        execute_approved(db, approval, adapter=adapter)
        assert adapter.calls == 2


@pytest.mark.parametrize("invalid_detail", ["invalid\x00detail", "invalid\ud800"])
def test_adapter_database_unsafe_detail_is_ambiguous(invalid_detail):
    class InvalidDetail:
        def execute(self, request):
            return ActionResult("succeeded", invalid_detail)

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=InvalidDetail())
        execution = db.scalar(select(ActionExecution))
        assert execution.state == "ambiguous"
        assert approval.next_attempt_at is None
        assert invalid_detail not in execution.detail


def test_adapter_cannot_mutate_nested_reviewed_evidence():
    class MutatingAdapter:
        def execute(self, request):
            request.reviewed_evidence["nested"]["value"] = "changed"
            return ActionResult("succeeded", "Synthetic result")

    with TestingSession() as db:
        approval = create_approval(
            db,
            "exception",
            "order",
            123,
            "review_delayed_order",
            {"order_number": "#123", "nested": {"value": "reviewed"}},
        )
        decide_approval(db, approval.id, "approved", "operator")
        original_hash = approval.evidence_hash
        execute_approved(db, approval, adapter=MutatingAdapter())
        assert approval.execution_status == "succeeded"
        assert approval.supporting_facts["nested"]["value"] == "reviewed"
        assert approval.evidence_hash == original_hash


def test_scheduled_attempt_checkpoint_survives_interrupted_adapter():
    from app.services.execution import ATTEMPT_CHECKPOINT

    class Interrupted(BaseException):
        pass

    class CrashAdapter:
        def execute(self, request):
            with TestingSession() as other:
                saved = other.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == request.idempotency_key
                    )
                )
                assert saved.state == "started"
                assert saved.detail == ATTEMPT_CHECKPOINT
                assert saved.attempts == request.attempt
                assert saved.evidence_hash == request.evidence_hash
            raise Interrupted

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        approval_id = approval.id
        with pytest.raises(Interrupted):
            execute_approved(db, approval, adapter=CrashAdapter(), durable=True)
        db.rollback()

    class RecordingAdapter:
        calls = 0

        def execute(self, request):
            self.calls += 1
            return ActionResult("succeeded", "Unexpected invocation")

    adapter = RecordingAdapter()
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execute_approved(db, approval, adapter=adapter, durable=True)
        assert approval.execution_status == "queued"
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        execute_approved(db, approval, adapter=adapter, durable=True)
        db.commit()
        assert approval.execution_status == "ambiguous"
        assert approval.attempts == 1
        assert approval.next_attempt_at is None
        execution = db.scalar(select(ActionExecution))
        assert execution.state == "ambiguous" and execution.attempts == 1
        assert db.scalar(select(Audit).where(Audit.event == "action_attempt_prepared"))
        assert adapter.calls == 0


def test_durable_retry_reuses_identity_and_persists_new_attempt(monkeypatch):
    monkeypatch.setattr(settings, "max_action_attempts", 3)
    requests = []

    class RetryAdapter:
        def execute(self, request):
            requests.append(request)
            state = "retryable" if request.attempt == 1 else "succeeded"
            return ActionResult(state, "Synthetic result")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=RetryAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "retryable"
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        execute_approved(db, approval, adapter=RetryAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "succeeded"
        assert requests[0].idempotency_key == requests[1].idempotency_key
        assert [request.attempt for request in requests] == [1, 2]
        execution = db.scalar(select(ActionExecution))
        assert execution.state == "succeeded" and execution.attempts == 2
        execute_approved(db, approval, adapter=RetryAdapter(), durable=True)
        assert len(requests) == 2


def test_prepared_checkpoint_revalidates_source_after_commit(monkeypatch):
    calls = []

    class RecordingAdapter:
        def execute(self, request):
            calls.append(request)
            return ActionResult("succeeded", "Unexpected invocation")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        original_commit = db.commit
        changed = False

        def commit_and_change_source():
            nonlocal changed
            original_commit()
            if not changed:
                changed = True
                with TestingSession() as other:
                    order = other.get(Order, 123)
                    order.fulfillment_status = "fulfilled"
                    other.commit()

        monkeypatch.setattr(db, "commit", commit_and_change_source)
        execute_approved(db, approval, adapter=RecordingAdapter(), durable=True)
        original_commit()
        assert changed and calls == []
        assert approval.execution_status == "ambiguous"
        assert db.scalar(select(ActionExecution)).attempts == 1


def test_scheduled_batch_preserves_earlier_result_on_later_database_failure(monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.routes import integrations

    with TestingSession() as db:
        ids = []
        for subject in (123, 124):
            approval = create_approval(
                db, "exception", "order", subject, "review_delayed_order", {}
            )
            decide_approval(db, approval.id, "approved", "operator")
            ids.append(approval.id)

    def interrupted_batch(db, approval, **kwargs):
        if approval.id == ids[1]:
            raise OperationalError("synthetic", {}, RuntimeError("synthetic database outage"))
        return execute_approved(db, approval, **kwargs)

    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    monkeypatch.setattr(integrations, "execute_approved", interrupted_batch)
    assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 503
    with TestingSession() as db:
        assert db.get(Approval, ids[0]).execution_status == "succeeded"
        assert db.get(Approval, ids[1]).execution_status == "queued"
    monkeypatch.setattr(integrations, "execute_approved", execute_approved)
    assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200
    with TestingSession() as db:
        assert all(db.get(Approval, aid).execution_status == "succeeded" for aid in ids)
        assert len(db.scalars(select(ActionExecution)).all()) == 2
        assert all(item.attempts == 1 for item in db.scalars(select(ActionExecution)))


def test_started_checkpoint_recovery_guidance_blocks_retry():
    from app.recovery import recovery_counts, recovery_page
    from app.services.execution import ATTEMPT_CHECKPOINT

    sign_in()
    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        approval.attempts = 1
        approval.next_attempt_at = utcnow() + timedelta(seconds=30)
        db.add(
            ActionExecution(
                idempotency_key=f"approval:{approval.id}",
                proposed_action=approval.proposed_action,
                evidence_hash=approval.evidence_hash,
                state="started",
                detail=ATTEMPT_CHECKPOINT,
                attempts=1,
            )
        )
        db.commit()
        aid = approval.id
        assert recovery_counts(db)["uncertain"] == 1
        rows, _, _, _ = recovery_page(db, category="uncertain")
        assert rows[0]["raw_state"] == "started"
        assert "do not retry" in rows[0]["next_action"]
    response = client.get(f"/approvals/{aid}")
    assert response.status_code == 200
    assert "Execution outcome not recorded" in response.text
    assert "Retrying is blocked" in response.text


def test_persisted_action_retry_respects_reduced_budget(monkeypatch):
    monkeypatch.setattr(settings, "max_action_attempts", 3)
    calls = []

    class Adapter:
        def execute(self, request):
            calls.append(request)
            return ActionResult("retryable", "Synthetic definite non-execution")

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=Adapter(), durable=True)
        assert approval.execution_status == "retryable"
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
        aid = approval.id

    monkeypatch.setattr(settings, "max_action_attempts", 1)
    with TestingSession() as db:
        approval = db.get(Approval, aid)
        execute_approved(db, approval, adapter=Adapter(), durable=True)
        db.commit()
        execution = db.scalar(select(ActionExecution))
        assert execution.state == "exhausted" and execution.attempts == 1
        assert approval.execution_status == "exhausted" and approval.next_attempt_at is None
        assert len(calls) == 1
        queue_approval_retry(db, aid, "operator")
        execute_approved(db, approval, adapter=Adapter(), durable=True)
        db.commit()
        assert approval.execution_status == "exhausted"
        assert [request.attempt for request in calls] == [1, 2]
        assert calls[0].idempotency_key == calls[1].idempotency_key


@pytest.mark.parametrize("state", ["succeeded", "retryable", "exhausted", "ambiguous"])
def test_adapter_result_text_never_reaches_persisted_or_operator_evidence(state):
    marker = "synthetic-private-adapter-detail buyer@example.test"

    class UntrustedDetail:
        def execute(self, request):
            return ActionResult(state, marker)

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=UntrustedDetail(), durable=True)
        db.commit()
        approval_id = approval.id
        execution = db.scalar(select(ActionExecution))
        assert execution.state == approval.execution_status == state
        assert marker not in execution.detail
        assert marker not in (approval.failure_detail or "")
        assert execution.detail.startswith("Adapter")
        assert bool(approval.next_attempt_at) is (state == "retryable")
        assert all(marker not in str(event.details) for event in db.scalars(select(Audit)))
    sign_in()
    page = client.get(f"/approvals/{approval_id}")
    assert page.status_code == 200
    assert marker not in page.text


def test_structured_adapter_retry_after_is_persisted_and_not_shortened(monkeypatch):
    monkeypatch.setattr(settings, "mock_retry_after_seconds", 0)
    calls = []

    class SandboxAdapter:
        def execute(self, request):
            calls.append(request)
            return ActionResult("retryable", "Synthetic non-execution", 7200)

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        started = utcnow()
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "retryable"
        assert as_utc(approval.next_attempt_at) >= started + timedelta(seconds=7200)
        deadline = as_utc(approval.next_attempt_at)
        event = db.scalar(select(Audit).where(Audit.event == "action_execution_retryable"))
        assert event.details["retry_after_seconds"] == 7200
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        assert len(calls) == 1 and as_utc(approval.next_attempt_at) == deadline
        queue_approval_retry(db, approval.id, "operator")
        assert as_utc(approval.next_attempt_at) == deadline


@pytest.mark.parametrize(
    ("state", "hint"),
    [("retryable", True), ("retryable", -1), ("retryable", 86401), ("succeeded", 30)],
)
def test_invalid_adapter_retry_metadata_is_ambiguous(state, hint):
    class SandboxAdapter:
        def execute(self, request):
            return ActionResult(state, "Synthetic result", hint)

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "ambiguous"
        assert approval.next_attempt_at is None


def test_explicit_store_change_blocks_previously_approved_delayed_order(monkeypatch):
    from app.workers import scan_delayed_orders

    calls = []

    class SandboxAdapter:
        def execute(self, request):
            calls.append(request)
            return ActionResult("succeeded", "Unexpected result")

    monkeypatch.setattr(settings, "shopify_store_domain", "test.myshopify.com")
    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        monkeypatch.setattr(settings, "shopify_store_domain", "new.myshopify.com")
        db.add(
            Order(
                shop_domain="test.myshopify.com",
                external_id="other-delayed",
                order_number="#OTHER",
                created_at=utcnow() - timedelta(hours=settings.order_delay_hours + 1),
            )
        )
        db.commit()
        assert scan_delayed_orders(db) == (0, 0, False)
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "evidence_changed"
        assert db.scalar(select(ActionExecution)) is None
        assert not calls


def test_exhausted_provider_attempt_retains_supplied_retry_after_for_manual_retry(monkeypatch):
    monkeypatch.setattr(settings, "max_action_attempts", 1)
    calls = []

    class SandboxAdapter:
        def execute(self, request):
            calls.append(request)
            return ActionResult("retryable", "Synthetic definite non-execution", 7200)

    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 123, "review_delayed_order", {"order_number": "#123"}
        )
        decide_approval(db, approval.id, "approved", "operator")
        start = utcnow()
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        db.commit()
        assert approval.execution_status == "exhausted"
        deadline = as_utc(approval.next_attempt_at)
        assert deadline >= start + timedelta(seconds=7200)
        queue_approval_retry(db, approval.id, "operator")
        assert as_utc(approval.next_attempt_at) == deadline
        execute_approved(db, approval, adapter=SandboxAdapter(), durable=True)
        db.commit()
        assert len(calls) == 1
        event = db.scalar(select(Audit).where(Audit.event == "action_execution_exhausted"))
        assert event.details["retry_after_seconds"] == 7200


def test_authorization_guard_denies_decision_before_any_mutation():
    from fastapi import HTTPException

    def expired():
        raise HTTPException(401, "Synthetic expired session")

    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", 2970, "send_reply", {"draft": "Reviewed"}
        )
        db.commit()
        with pytest.raises(HTTPException) as exc:
            decide_approval(
                db, approval.id, "approved", "operator", authorize_change=expired
            )
        db.rollback()
        assert exc.value.status_code == 401
        assert approval.status == "pending" and approval.actor is None
        assert approval.execution_status == "not_started"
        assert db.scalar(select(ActionExecution)) is None
