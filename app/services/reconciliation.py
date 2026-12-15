"""Append-only execution reconciliation and bounded assertion history."""

from sqlalchemy import func, select

from app.models import ActionExecution, ExecutionReconciliation
from app.privacy import valid_text_fields
from app.reconciliation_guard import valid_confirmation, valid_history
from app.services.approvals import lock_approval_lifecycle
from app.services.common import audit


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


def reconciliation_field_errors(outcome, explanation, reference):
    """Validate correction fields without consulting or mutating execution history."""
    errors = {}
    if not valid_text_fields(outcome) or outcome not in (
        "confirmed_completed",
        "confirmed_not_executed",
        "still_unknown",
    ):
        errors["outcome"] = "Choose a valid reconciliation outcome"
    if not valid_text_fields(explanation) or not 10 <= len(explanation.strip()) <= 2000:
        errors["explanation"] = "Provide an explanation between 10 and 2000 characters"
    if not valid_text_fields(reference) or len(reference.strip()) > 240:
        errors["reference"] = "Supporting reference must be 240 characters or fewer"
    elif outcome in ("confirmed_completed", "confirmed_not_executed") and not reference.strip():
        errors["reference"] = "A supporting reference is required for a confirmed outcome"
    return errors


def reconcile_approval_execution(
    db,
    approval_id,
    outcome,
    explanation,
    reference,
    actor,
    synthetic=False,
    *,
    observed_revision=None,
    authorize_change=None,
):
    """Append an operator assertion without changing the original execution."""
    if not valid_text_fields(outcome, explanation, reference, actor):
        raise ValueError("Invalid reconciliation fields")
    errors = reconciliation_field_errors(outcome, explanation or "", reference or "")
    if errors:
        raise ValueError(next(iter(errors.values())))
    explanation = (explanation or "").strip()
    reference = (reference or "").strip() or None

    approval = lock_approval_lifecycle(db, approval_id)
    execution = db.scalar(
        select(ActionExecution)
        .where(ActionExecution.idempotency_key == f"approval:{approval.id}")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not execution:
        raise ValueError("No persisted execution is available to reconcile")
    latest = db.scalar(
        select(ExecutionReconciliation)
        .where(ExecutionReconciliation.action_execution_id == execution.id)
        .order_by(ExecutionReconciliation.revision.desc(), ExecutionReconciliation.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if not valid_confirmation(db, approval) or not valid_history(db, approval, execution):
        raise ValueError(
            "The saved reconciliation history is inconsistent; inspect it before appending."
        )
    if approval.status != "approved" or execution.state != "ambiguous":
        raise ValueError("Only an approved ambiguous execution can be reconciled")
    if approval.execution_status not in (
        "ambiguous",
        "disputed",
        "reconciled_completed",
        "reconciled_not_executed",
    ):
        raise ValueError("This approval is not in a state that supports reconciliation")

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
            raise ValueError(
                "Conflicting evidence changed. Review the latest assertion before resolving."
            )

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
    if authorize_change:
        authorize_change()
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
