from copy import deepcopy
from datetime import timedelta

from sqlalchemy import String, cast, exists, func, literal, select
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
    Case,
    ExecutionReconciliation,
    utcnow,
)
from app.privacy import valid_text_fields
from app.services.approvals import (
    ACTION_CONTRACTS,
    create_approval,
    current_approval_evidence_hash,
    lock_approval_lifecycle,
    lock_approval_sources,
    replacement_approval_facts,
)
from app.services.common import as_utc, audit


def subject_execution_keys(subject_type, subject_id, excluding=None):
    """Select execution keys in SQL without loading every subject revision."""
    query = select(literal("approval:") + cast(Approval.id, String)).where(
        Approval.subject_type == subject_type,
        Approval.subject_id == subject_id,
    )
    return query.where(Approval.id != excluding) if excluding is not None else query


def prior_terminal_execution(db, approval):
    latest_reconciliation = aliased(ExecutionReconciliation)
    successor = aliased(ExecutionReconciliation)
    confirmed_nonexecution = exists(
        select(1)
        .select_from(latest_reconciliation)
        .where(
            latest_reconciliation.action_execution_id == ActionExecution.id,
            latest_reconciliation.outcome == "confirmed_not_executed",
            ~exists(
                select(1)
                .select_from(successor)
                .where(successor.previous_reconciliation_id == latest_reconciliation.id)
            ),
        )
    )
    return db.scalar(
        select(ActionExecution)
        .where(
            ActionExecution.idempotency_key.in_(
                subject_execution_keys(
                    approval.subject_type, approval.subject_id, excluding=approval.id
                )
            ),
            ActionExecution.state.in_(["started", "succeeded", "ambiguous"]),
            ~confirmed_nonexecution,
        )
        .order_by(ActionExecution.id.desc())
    )


def execution_reconciliation_history(db, execution_id, page=1):
    """Return a bounded history page and its total for one execution."""
    total = (
        db.scalar(
            select(func.count())
            .select_from(ExecutionReconciliation)
            .where(ExecutionReconciliation.action_execution_id == execution_id)
        )
        or 0
    )
    pages = max(1, (total + 19) // 20)
    page = min(max(1, int(page or 1)), pages)
    rows = db.scalars(
        select(ExecutionReconciliation)
        .where(ExecutionReconciliation.action_execution_id == execution_id)
        .order_by(ExecutionReconciliation.revision.desc(), ExecutionReconciliation.id.desc())
        .offset((page - 1) * 20)
        .limit(20)
    ).all()
    rows.reverse()
    return rows, total, page, pages


def refresh_approval(db, approval_id, actor):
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
    prior_execution = prior_terminal_execution(db, approval)
    if not reconciled_not_executed:
        prior_execution = prior_execution or db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        )
    if prior_execution and prior_execution.state in ("started", "succeeded", "ambiguous"):
        raise ValueError(
            "A prior execution is completed, started, or uncertain; inspect its outcome before creating a replacement."
        )
    differences = services_api.approval_freshness_differences(db, approval)
    if not differences and not reconciled_not_executed:
        raise ValueError("The approval evidence is current; refresh is not needed.")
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


def queue_approval_retry(db, approval_id, actor):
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
        select(ActionExecution).where(ActionExecution.idempotency_key == f"approval:{approval.id}")
    )
    if current_execution and current_execution.state in ("started", "succeeded", "ambiguous"):
        raise ValueError(
            "The recorded execution may have completed; inspect its outcome before retrying"
        )
    if prior_terminal_execution(db, approval):
        raise ValueError(
            "Another approval revision has a terminal or uncertain outcome; inspect it before retrying"
        )
    if is_resolved_block:
        lock_approval_sources(db, approval)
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


def reconcile_approval_execution(
    db, approval_id, outcome, explanation, reference, actor, synthetic=False, *, observed_revision=None
):
    """Append an operator assertion without changing the original execution."""
    if not valid_text_fields(outcome, explanation, reference, actor):
        raise ValueError("Invalid reconciliation fields")
    outcomes = {"confirmed_completed", "confirmed_not_executed", "still_unknown"}
    if outcome not in outcomes:
        raise ValueError("Choose a valid reconciliation outcome")
    explanation = (explanation or "").strip()
    reference = (reference or "").strip() or None
    if len(explanation) < 10 or len(explanation) > 2000:
        raise ValueError("Provide an explanation between 10 and 2000 characters")
    if reference and len(reference) > 240:
        raise ValueError("Supporting reference must be 240 characters or fewer")
    if outcome in ("confirmed_completed", "confirmed_not_executed") and not reference:
        raise ValueError("A supporting reference is required for a confirmed outcome")

    approval = lock_approval_lifecycle(db, approval_id)
    execution = db.scalar(
        select(ActionExecution)
        .where(ActionExecution.idempotency_key == f"approval:{approval.id}")
        .with_for_update()
    )
    if not execution:
        raise ValueError("No persisted execution is available to reconcile")
    latest = db.scalar(
        select(ExecutionReconciliation)
        .where(ExecutionReconciliation.action_execution_id == execution.id)
        .order_by(ExecutionReconciliation.revision.desc(), ExecutionReconciliation.id.desc())
        .limit(1)
    )
    asserted_outcome = outcome
    if latest:
        same_request = (
            (latest.asserted_outcome or latest.outcome) == outcome
            and latest.explanation == explanation
            and latest.reference == reference
            and latest.actor == actor
            and latest.synthetic == bool(synthetic)
        )
        if same_request:
            return latest
        # A delayed retry of an older assertion must never resolve a newer
        # dispute or change the current conclusion. The lifecycle lock covers
        # this history lookup and the append below.
        prior_replay = db.scalar(
            select(ExecutionReconciliation.id)
            .where(
                ExecutionReconciliation.action_execution_id == execution.id,
                func.coalesce(
                    ExecutionReconciliation.asserted_outcome, ExecutionReconciliation.outcome
                )
                == outcome,
                ExecutionReconciliation.explanation == explanation,
                ExecutionReconciliation.reference == reference,
                ExecutionReconciliation.actor == actor,
                ExecutionReconciliation.synthetic == bool(synthetic),
            )
            .limit(1)
        )
        if prior_replay is not None:
            raise ValueError("This assertion is already in history. Review the current conclusion.")
        if (
            latest.outcome == "conflicting_evidence"
            and outcome != "still_unknown"
            and observed_revision is not None
            and observed_revision != latest.revision
        ):
            raise ValueError("Conflicting evidence changed. Review the latest assertion before resolving.")
    if approval.status != "approved" or execution.state != "ambiguous":
        raise ValueError("Only an approved ambiguous execution can be reconciled")
    if approval.execution_status not in (
        "ambiguous",
        "disputed",
        "reconciled_completed",
        "reconciled_not_executed",
    ):
        raise ValueError("This approval is not in a state that supports reconciliation")

    prior_definitive = db.scalar(
        select(ExecutionReconciliation)
        .where(
            ExecutionReconciliation.action_execution_id == execution.id,
            ExecutionReconciliation.outcome.in_(("confirmed_completed", "confirmed_not_executed")),
        )
        .order_by(ExecutionReconciliation.revision.desc(), ExecutionReconciliation.id.desc())
        .limit(1)
    )
    conflict = bool(
        latest
        and latest.outcome != "conflicting_evidence"
        and prior_definitive
        and prior_definitive.outcome != outcome
    )
    if conflict:
        asserted_outcome = outcome
        outcome = "conflicting_evidence"
    revision = (latest.revision + 1) if latest else 1

    correlation_id = (approval.supporting_facts or {}).get(
        "correlation_id"
    ) or f"approval:{approval.id}"
    reconciliation = ExecutionReconciliation(
        action_execution_id=execution.id,
        approval_id=approval.id,
        revision=revision,
        previous_reconciliation_id=latest.id if latest else None,
        outcome=outcome,
        asserted_outcome=asserted_outcome if conflict else None,
        explanation=explanation,
        reference=reference,
        actor=actor,
        correlation_id=correlation_id,
        synthetic=bool(synthetic),
    )
    db.add(reconciliation)
    approval.execution_status = {
        "confirmed_completed": "reconciled_completed",
        "confirmed_not_executed": "reconciled_not_executed",
        "still_unknown": "ambiguous",
        "conflicting_evidence": "disputed",
    }[outcome]
    approval.failure_detail = (
        "Operator recorded the outcome as completed; the original execution remains ambiguous and no provider was queried."
        if outcome == "confirmed_completed"
        else "Operator recorded that no execution occurred; a new human approval is required before another mock action."
        if outcome == "confirmed_not_executed"
        else f"Conflicting evidence: previous conclusion was {prior_definitive.outcome}; the new assertion is {asserted_outcome}. Keep action recovery blocked until a new supported conclusion is recorded."
        if outcome == "conflicting_evidence"
        else "The outcome remains unknown; retries and replacement approvals remain blocked."
    )
    audit(
        db,
        "approval",
        approval.id,
        "execution_outcome_reconciled",
        actor,
        details={
            "execution_id": execution.id,
            "outcome": outcome,
            "asserted_outcome": asserted_outcome if conflict else None,
            "revision": revision,
            "previous_reconciliation_id": latest.id if latest else None,
            "explanation": explanation,
            "reference": reference,
            "original_execution_state": execution.state,
            "synthetic": bool(synthetic),
        },
        correlation_id=correlation_id,
    )
    db.commit()
    return reconciliation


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
        audit(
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
            or not approval.next_attempt_at
            or as_utc(approval.next_attempt_at) <= utcnow()
            or services_api.approval_freshness_differences(db, approval)
            or prior_terminal_execution(db, approval)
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
    approval.next_attempt_at = (
        utcnow()
        + timedelta(seconds=retry_delay(execution.attempts, settings.mock_retry_after_seconds))
        if execution.state == "retryable"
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
