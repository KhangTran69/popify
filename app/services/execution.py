from copy import deepcopy
from datetime import timedelta

from sqlalchemy import String, and_, cast, func, literal, or_, select
from sqlalchemy.orm import aliased

from app import services as services_api
from app.action_provider import (
    ActionRequest,
    MockActionAdapter,
    normalize_adapter_result,
)
from app.config import settings
from app.db import bound_worker_lock_wait
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Order,
    utcnow,
)
from app.outcome import (
    own_execution_conflict,
    own_missing_execution,
    prior_missing_execution,
    terminal_execution_conflict,
)
from app.reconciliation_guard import confirmed_reconciliation, valid_confirmation
from app.services.approvals import (
    ACTION_CONTRACTS,
    create_approval,
    current_approval_evidence_hash,
    lock_approval_lifecycle,
    lock_approval_sources,
    pending_order_link_candidate,
    replacement_approval_facts,
)
from app.services.common import as_utc, audit
from app.store_scope import case_scope_allowed


def subject_execution_keys(subject_type, subject_id, excluding=None):
    """Select execution keys in SQL without loading every subject revision."""
    query = select(literal("approval:") + cast(Approval.id, String)).where(
        Approval.subject_type == subject_type,
        Approval.subject_id == subject_id,
    )
    return query.where(Approval.id != excluding) if excluding is not None else query


def prior_terminal_execution(db, approval):
    prior = aliased(Approval)
    return db.scalar(
        select(ActionExecution)
        .join(
            prior, ActionExecution.idempotency_key == literal("approval:") + cast(prior.id, String)
        )
        .where(
            prior.subject_type == approval.subject_type,
            prior.subject_id == approval.subject_id,
            prior.id != approval.id,
            or_(
                terminal_execution_conflict(ActionExecution, prior),
                and_(
                    ActionExecution.state.in_(["started", "succeeded", "ambiguous"]),
                    ~confirmed_reconciliation(ActionExecution, prior, "reconciled_not_executed"),
                ),
            ),
        )
        .order_by(ActionExecution.id.desc())
    )


def refresh_approval(db, approval_id, actor, *, authorize_change=None, observed_order_link=None):
    """Create a new pending revision while preserving the original approval record."""
    approval = lock_approval_lifecycle(db, approval_id)
    if approval.replacement_approval_id:
        return db.get(Approval, approval.replacement_approval_id)
    reconciled_not_executed = (
        approval.status == "approved" and approval.execution_status == "reconciled_not_executed"
    )
    eligible = (
        approval.status == "pending"
        or (approval.status == "approved" and approval.execution_status == "evidence_changed")
        or reconciled_not_executed
    )
    if not eligible:
        raise ValueError(
            "Only a pending, stale, or confirmed-not-executed approval can be refreshed."
        )
    lock_approval_sources(db, approval)
    if reconciled_not_executed and not valid_confirmation(db, approval):
        raise ValueError("The saved non-execution assertion is inconsistent; inspect its history.")
    if own_missing_execution(db, approval) or prior_missing_execution(db, approval):
        raise ValueError("An execution record is missing; inspect its outcome before replacement.")
    if own_execution_conflict(db, approval):
        raise ValueError(
            "Execution records disagree; inspect the saved outcome before replacement."
        )
    if prior_terminal_execution(db, approval):
        raise ValueError(
            "A prior execution may have acted; inspect its outcome before replacement."
        )
    prior_execution = None
    if not reconciled_not_executed:
        prior_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        )
    if prior_execution and prior_execution.state in ("started", "succeeded", "ambiguous"):
        raise ValueError(
            "A prior execution is completed, started, or uncertain; inspect its outcome before creating a replacement."
        )
    differences = services_api.approval_freshness_differences(db, approval)
    candidate = None
    if observed_order_link is not None:
        candidate = pending_order_link_candidate(db, approval)
        if candidate is None or candidate[1] != observed_order_link:
            raise ValueError("The proposed order link changed; review the current inquiry.")
        # Lock the proposed order before rechecking its identity and facts.
        db.scalar(
            select(Order)
            .where(Order.id == candidate[0].id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        candidate = pending_order_link_candidate(db, approval)
        if candidate is None or candidate[1] != observed_order_link:
            raise ValueError("The proposed order link changed; review the current inquiry.")
    elif not differences and not reconciled_not_executed:
        raise ValueError("The approval evidence is current; refresh is not needed.")
    if authorize_change:
        authorize_change()
    if candidate is not None:
        case = db.get(Case, approval.subject_id)
        case.order_id = candidate[0].id
        audit(
            db,
            "case",
            case.id,
            "support_order_link_confirmed",
            actor,
            details={"previous_approval_id": approval.id, "order_id": candidate[0].id},
            correlation_id=case.correlation_id,
        )
        differences.append("A reviewer explicitly confirmed the newly verified order link.")
        db.flush()
    action, facts = replacement_approval_facts(db, approval, actor)
    if (approval.kind, approval.subject_type, action) not in ACTION_CONTRACTS:
        raise ValueError("The current action has no registered mock adapter.")
    latest_revision = (
        db.scalar(
            select(func.max(Approval.revision)).where(
                Approval.kind == approval.kind,
                Approval.subject_type == approval.subject_type,
                Approval.subject_id == approval.subject_id,
            )
        )
        or 0
    )
    replacement = create_approval(
        db,
        approval.kind,
        approval.subject_type,
        approval.subject_id,
        action,
        facts,
        revision=latest_revision + 1,
    )
    approval.replacement_approval_id = replacement.id
    if approval.status == "pending":
        approval.status = "superseded"
    audit(
        db,
        "approval",
        approval.id,
        "approval_replaced_with_fresh_evidence",
        actor,
        details={"replacement_approval_id": replacement.id, "differences": differences},
        correlation_id=facts.get("correlation_id"),
    )
    audit(
        db,
        "approval",
        replacement.id,
        "approval_refreshed_from_previous_revision",
        actor,
        details={"previous_approval_id": approval.id},
        correlation_id=facts.get("correlation_id"),
    )
    db.commit()
    return replacement


def retry_delay(attempt, retry_after=None):
    """Retry-After is a lower bound; exponential backoff is capped at 1 hour."""
    return max(
        min(3600, settings.retry_base_seconds * 2 ** min(attempt - 1, 10)),
        retry_after or 0,
    )


def queue_approval_retry(db, approval_id, actor, *, authorize_change=None):
    """Queue one operator-authorized retry under the subject lifecycle lock."""
    approval = lock_approval_lifecycle(db, approval_id)
    if approval.replacement_approval_id:
        raise ValueError("This approval was replaced and cannot be retried")
    is_resolved_block = approval.execution_status == "blocked_prior_outcome"
    if approval.status != "approved" or approval.execution_status not in (
        "failed",
        "retryable",
        "exhausted",
        "blocked_prior_outcome",
    ):
        raise ValueError("Action is not retryable; ambiguous outcomes require reconciliation")
    current_execution = db.scalar(
        select(ActionExecution)
        .where(ActionExecution.idempotency_key == f"approval:{approval.id}")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if own_execution_conflict(db, approval):
        raise ValueError("Execution records disagree; inspect the saved outcome before retrying.")
    if current_execution and current_execution.state in ("started", "succeeded", "ambiguous"):
        raise ValueError(
            "The recorded execution may have completed; inspect its outcome before retrying"
        )
    if own_missing_execution(db, approval) or prior_missing_execution(db, approval):
        raise ValueError("An execution record is missing; inspect its outcome before retrying.")
    if prior_terminal_execution(db, approval):
        raise ValueError(
            "Another approval revision has a terminal or uncertain outcome; inspect it before retrying"
        )
    lock_approval_sources(db, approval)
    if approval.subject_type not in ("case", "order"):
        raise ValueError("Unsupported approval subject; preserve the record for review")
    if approval.subject_type == "case" and not case_scope_allowed(db, approval.subject_id):
        raise ValueError("Inquiry is outside the selected store or lacks scope evidence")
    if approval.subject_type == "order":
        order = db.get(Order, approval.subject_id)
        if order is None or (
            settings.shopify_store_domain and order.shop_domain != settings.shopify_store_domain
        ):
            raise ValueError("Order is outside the selected store or lacks scope evidence")
    if authorize_change:
        authorize_change()
    if is_resolved_block:
        differences = services_api.approval_freshness_differences(db, approval)
        if differences:
            approval.execution_status = "evidence_changed"
            approval.failure_detail = "The earlier execution was confirmed not executed, but this approval's evidence is stale. Review current facts before creating a fresh approval."
            audit(
                db,
                "approval",
                approval.id,
                "resolved_block_stale_evidence",
                actor,
                details={"differences": differences},
                correlation_id=(approval.supporting_facts or {}).get("correlation_id"),
            )
            db.commit()
            return approval
        if (approval.kind, approval.subject_type, approval.proposed_action) not in ACTION_CONTRACTS:
            approval.execution_status = "invalid_action"
            approval.failure_detail = (
                "Execution blocked: the approved action has no registered mock adapter."
            )
            audit(
                db,
                "approval",
                approval.id,
                "action_execution_invalid_action",
                actor,
                details={"action": approval.proposed_action},
                correlation_id=(approval.supporting_facts or {}).get("correlation_id"),
            )
            db.commit()
            return approval
    approval.execution_status = "queued"
    approval.failure_detail = None
    if approval.next_attempt_at is None:
        approval.next_attempt_at = utcnow()
    audit(
        db,
        "approval",
        approval.id,
        "prior_outcome_resolved_requeued" if is_resolved_block else "manual_retry_queued",
        actor,
    )
    db.commit()
    return approval


ATTEMPT_CHECKPOINT = "Durable mock attempt prepared; terminal result not recorded."
ATTEMPT_GRACE_SECONDS = 30


def quarantine_started(db, approval, execution, reason):
    execution.state = "ambiguous"
    execution.detail = (
        "A prior attempt was recorded without a terminal result. Reconcile before any new action."
    )
    execution.updated_at = utcnow()
    approval.execution_status = "ambiguous"
    approval.failure_detail = execution.detail
    approval.next_attempt_at = None
    audit(
        db,
        "approval",
        approval.id,
        "action_execution_ambiguous",
        details={"reason": reason, "attempt": execution.attempts},
        correlation_id=(approval.supporting_facts or {}).get("correlation_id"),
    )
    db.flush()


def preparation_is_current(db, approval_id, preparation_id, request):
    """Require the exact committed, unresolved preparation before invoking an adapter."""
    events = db.scalars(
        select(Audit)
        .where(
            Audit.entity_type == "approval",
            Audit.entity_id == approval_id,
            Audit.event.in_(
                (
                    "action_attempt_prepared",
                    "action_execution_succeeded",
                    "action_execution_ambiguous",
                    "action_execution_retryable",
                    "action_execution_exhausted",
                )
            ),
            Audit.details["attempt"].as_integer() == request.attempt,
        )
        .limit(2)
        .execution_options(populate_existing=True)
    ).all()
    return (
        len(events) == 1
        and events[0].id == preparation_id
        and events[0].event == "action_attempt_prepared"
        and events[0].details
        == {
            "attempt": request.attempt,
            "action": request.action_name,
            "evidence_hash": request.evidence_hash,
        }
    )


def execute_approved(db, approval, mock_outcome=None, *, adapter=None, durable=False):
    """Run a mock action; scheduled workers persist a checkpoint before invocation.

    The preview callback intentionally remains atomic with its local decision.
    No production provider implementation is registered by this protocol.
    """
    if durable:
        bound_worker_lock_wait(db)
    approval = lock_approval_lifecycle(db, approval.id)
    if approval.status != "approved":
        raise PermissionError("operator approval is required")
    if approval.replacement_approval_id:
        if approval.execution_status in (
            "succeeded",
            "ambiguous",
            "disputed",
            "reconciled_completed",
            "reconciled_not_executed",
        ):
            return
        approval.execution_status = "superseded"
        approval.failure_detail = (
            "Execution blocked: this approval has been replaced by a newer revision."
        )
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_blocked_replaced_approval",
            details={"replacement_approval_id": approval.replacement_approval_id},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    lock_approval_sources(db, approval)
    key = f"approval:{approval.id}"
    execution = db.scalar(
        select(ActionExecution)
        .where(ActionExecution.idempotency_key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not execution and own_missing_execution(db, approval):
        if approval.execution_status in ("queued", "retryable"):
            approval.execution_status = "ambiguous"
            approval.failure_detail = (
                "Execution evidence is missing. Preserve the original audit and investigate."
            )
            approval.next_attempt_at = None
            audit(
                db,
                "approval",
                approval.id,
                "action_execution_missing_record_blocked",
                correlation_id=approval.supporting_facts.get("correlation_id"),
            )
            db.flush()
        return
    if execution and own_execution_conflict(db, approval):
        if approval.execution_status in ("queued", "retryable"):
            approval.execution_status = "evidence_changed"
            approval.failure_detail = (
                "Execution records disagree. Preserve the original outcome evidence."
            )
            approval.next_attempt_at = None
            audit(
                db,
                "approval",
                approval.id,
                "action_execution_conflicting_record_blocked",
                correlation_id=approval.supporting_facts.get("correlation_id"),
            )
            db.flush()
        return
    if execution and execution.state == "started":
        if (
            durable
            and execution.detail == ATTEMPT_CHECKPOINT
            and approval.next_attempt_at
            and as_utc(approval.next_attempt_at) > utcnow()
        ):
            # Never take over another worker's prepared attempt.
            return
        quarantine_started(db, approval, execution, "persisted_started_attempt")
        return
    if execution and (
        execution.proposed_action not in (None, approval.proposed_action)
        or execution.evidence_hash not in (None, approval.evidence_hash)
    ):
        approval.execution_status = "evidence_changed"
        approval.failure_detail = "Execution blocked: the persisted execution does not match the reviewed action and evidence."
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_contract_mismatch",
            details={"action": approval.proposed_action},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    if execution and execution.state in ("succeeded", "ambiguous"):
        if approval.execution_status not in (
            "disputed",
            "reconciled_completed",
            "reconciled_not_executed",
        ):
            approval.execution_status = execution.state
        return
    missing_prior = prior_missing_execution(db, approval)
    if missing_prior:
        approval.execution_status = "blocked_prior_outcome"
        approval.failure_detail = (
            "Execution blocked: a related approval has missing execution evidence."
        )
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_blocked_prior_outcome",
            details={"prior_approval_id": missing_prior.id, "prior_state": "missing_execution"},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    prior_execution = prior_terminal_execution(db, approval)
    if prior_execution:
        approval.execution_status = "blocked_prior_outcome"
        approval.failure_detail = (
            "Execution blocked: another approval revision has a started, successful, "
            "or ambiguous outcome. Inspect that execution before taking further action."
        )
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_blocked_prior_outcome",
            details={
                "prior_execution_id": prior_execution.id,
                "prior_state": prior_execution.state,
            },
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    contract = (approval.kind, approval.subject_type, approval.proposed_action)
    current_hash = current_approval_evidence_hash(approval)
    if contract not in ACTION_CONTRACTS:
        approval.execution_status = "invalid_action"
        approval.failure_detail = (
            "Execution blocked: the approved action has no registered mock adapter."
        )
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_invalid_action",
            details={"action": approval.proposed_action},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    differences = services_api.approval_freshness_differences(db, approval)
    if differences:
        approval.execution_status = "evidence_changed"
        approval.failure_detail = "Execution blocked: evidence changed after the operator decision or source facts became stale. Create a fresh approval from current source facts."
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_evidence_changed",
            details={
                "current_evidence_hash": current_hash,
                "action": approval.proposed_action,
                "differences": differences,
            },
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    if not approval.evidence_hash:
        approval.evidence_hash = current_hash
        audit(
            db,
            "approval",
            approval.id,
            "legacy_evidence_sealed_at_execution",
            details={"evidence_hash": current_hash},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
    if approval.execution_status not in ("queued", "retryable"):
        return
    if approval.next_attempt_at and as_utc(approval.next_attempt_at) > utcnow():
        return
    if (
        approval.execution_status == "retryable"
        and execution
        and execution.state == "retryable"
        and execution.attempts >= settings.max_action_attempts
    ):
        # A reduced automatic retry budget must also apply to persisted retries.
        # An explicit operator requeue uses "queued" and permits one new attempt.
        execution.state = "exhausted"
        execution.updated_at = utcnow()
        approval.execution_status = "exhausted"
        approval.failure_detail = execution.detail
        approval.next_attempt_at = None
        audit(
            db,
            "approval",
            approval.id,
            "action_execution_exhausted",
            details={"attempt": execution.attempts, "reason": "retry_budget_reached"},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        return
    if not execution:
        execution = ActionExecution(
            idempotency_key=key,
            proposed_action=approval.proposed_action,
            evidence_hash=approval.evidence_hash,
            state="started",
            attempts=0,
        )
        db.add(execution)
        db.flush()
    else:
        execution.proposed_action = approval.proposed_action
        execution.evidence_hash = approval.evidence_hash
    execution.state = "started"
    execution.attempts += 1
    approval.attempts = execution.attempts
    request = ActionRequest(
        kind=approval.kind,
        subject_type=approval.subject_type,
        subject_id=approval.subject_id,
        action_name=approval.proposed_action,
        reviewed_evidence=deepcopy(approval.supporting_facts or {}),
        evidence_hash=approval.evidence_hash,
        idempotency_key=key,
        attempt=execution.attempts,
    )
    if durable:
        approval_id = approval.id
        execution.detail = ATTEMPT_CHECKPOINT
        execution.updated_at = utcnow()
        approval.next_attempt_at = utcnow() + timedelta(seconds=ATTEMPT_GRACE_SECONDS)
        preparation = audit(
            db,
            "approval",
            approval_id,
            "action_attempt_prepared",
            details={
                "attempt": request.attempt,
                "action": request.action_name,
                "evidence_hash": request.evidence_hash,
            },
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.flush()
        preparation_id = preparation.id
        # A lost process or failed result commit must not erase the attempt.
        db.commit()
        bound_worker_lock_wait(db)
        approval = lock_approval_lifecycle(db, approval_id)
        lock_approval_sources(db, approval)
        execution = db.scalar(
            select(ActionExecution)
            .where(ActionExecution.idempotency_key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            not execution
            or execution.state != "started"
            or execution.attempts != request.attempt
            or execution.detail != ATTEMPT_CHECKPOINT
        ):
            return
        if (
            approval.status != "approved"
            or approval.execution_status not in ("queued", "retryable")
            or approval.replacement_approval_id
            or approval.attempts != request.attempt
            or (approval.kind, approval.subject_type, approval.proposed_action) != request.action
            or approval.subject_id != request.subject_id
            or execution.proposed_action != request.action_name
            or execution.evidence_hash != request.evidence_hash
            or approval.evidence_hash != request.evidence_hash
            or not preparation_is_current(db, approval_id, preparation_id, request)
            or not approval.next_attempt_at
            or as_utc(approval.next_attempt_at) <= utcnow()
            or services_api.approval_freshness_differences(db, approval)
            or prior_terminal_execution(db, approval)
            or prior_missing_execution(db, approval)
            or own_execution_conflict(db, approval)
        ):
            quarantine_started(db, approval, execution, "prepared_attempt_no_longer_eligible")
            return
    outcome_adapter = adapter if adapter is not None else MockActionAdapter(outcome=mock_outcome)
    result = normalize_adapter_result(outcome_adapter, request)
    execution.state = result.state
    execution.detail = result.detail
    execution.updated_at = utcnow()
    approval.execution_status = execution.state
    approval.failure_detail = execution.detail if execution.state != "succeeded" else None
    retry_after = max(settings.mock_retry_after_seconds, result.retry_after_seconds or 0)
    approval.next_attempt_at = (
        utcnow() + timedelta(seconds=retry_delay(execution.attempts, retry_after))
        if execution.state == "retryable"
        or (execution.state == "exhausted" and result.retry_after_seconds is not None)
        else None
    )
    audit(
        db,
        "approval",
        approval.id,
        "action_execution_" + execution.state,
        details={
            "attempt": execution.attempts,
            "action": approval.proposed_action,
            "evidence_hash": approval.evidence_hash,
            **(
                {"retry_after_seconds": result.retry_after_seconds}
                if result.retry_after_seconds is not None
                else {}
            ),
        },
        correlation_id=approval.supporting_facts.get("correlation_id"),
    )
    if (
        execution.state == "succeeded"
        and approval.subject_type == "case"
        and approval.proposed_action == "send_reply"
    ):
        case = db.get(Case, approval.subject_id)
        if case:
            case.status = "resolved_mock"
    db.flush()
