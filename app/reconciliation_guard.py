"""Read-only consistency checks for recorded reconciliation assertions.

The operator assertion remains distinct from an execution result. A terminal
assertion cannot release another action if its persisted chain or audit differs.
"""

from sqlalchemy import String, and_, cast, exists, func, literal, or_, select
from sqlalchemy.orm import aliased

from app.models import ActionExecution, Approval, Audit, ExecutionReconciliation

CONFIRMED_STATES = {
    "reconciled_completed": "confirmed_completed",
    "reconciled_not_executed": "confirmed_not_executed",
}


def inconsistent_history(execution, approval):
    row = aliased(ExecutionReconciliation)
    predecessor = aliased(ExecutionReconciliation)
    linked_predecessor = exists(
        select(1)
        .select_from(predecessor)
        .where(
            predecessor.id == row.previous_reconciliation_id,
            predecessor.action_execution_id == row.action_execution_id,
            predecessor.approval_id == row.approval_id,
            predecessor.revision == row.revision - 1,
        )
        .correlate(row)
    )
    audit_scope = (
        Audit.entity_type == "approval",
        Audit.entity_id == row.approval_id,
        Audit.event == "execution_outcome_reconciled",
        Audit.details["revision"].as_integer() == row.revision,
    )
    audit_count = (
        select(func.count()).select_from(Audit).where(*audit_scope).correlate(row).scalar_subquery()
    )
    matching_audit = exists(
        select(1)
        .select_from(Audit)
        .where(
            *audit_scope,
            Audit.actor == row.actor,
            Audit.correlation_id == row.correlation_id,
            Audit.details["execution_id"].as_integer() == row.action_execution_id,
            Audit.details["outcome"].as_string() == row.outcome,
            Audit.details["asserted_outcome"]
            .as_string()
            .is_not_distinct_from(row.asserted_outcome),
            Audit.details["previous_reconciliation_id"]
            .as_integer()
            .is_not_distinct_from(row.previous_reconciliation_id),
            Audit.details["explanation"].as_string() == row.explanation,
            Audit.details["reference"].as_string().is_not_distinct_from(row.reference),
            Audit.details["original_execution_state"].as_string() == "ambiguous",
            Audit.details["synthetic"].as_boolean() == row.synthetic,
        )
        .correlate(row)
    )
    return exists(
        select(1)
        .select_from(row)
        .where(
            row.action_execution_id == execution.id,
            or_(
                row.approval_id != approval.id,
                and_(row.revision == 1, row.previous_reconciliation_id.is_not(None)),
                and_(row.revision > 1, ~linked_predecessor),
                audit_count != 1,
                ~matching_audit,
            ),
        )
        .correlate(execution, approval)
    )


def confirmed_reconciliation(execution, approval, state):
    latest = aliased(ExecutionReconciliation)
    later = aliased(ExecutionReconciliation)
    newer = exists(
        select(1)
        .select_from(later)
        .where(
            later.action_execution_id == latest.action_execution_id,
            later.revision > latest.revision,
        )
        .correlate(latest)
    )
    conclusion = exists(
        select(1)
        .select_from(latest)
        .where(
            latest.action_execution_id == execution.id,
            latest.approval_id == approval.id,
            latest.outcome == CONFIRMED_STATES[state],
            latest.reference.is_not(None),
            func.length(func.trim(latest.reference)) > 0,
            ~newer,
        )
        .correlate(execution, approval)
    )
    return and_(
        execution.id.is_not(None),
        execution.state == "ambiguous",
        approval.status == "approved",
        approval.execution_status == state,
        conclusion,
        ~inconsistent_history(execution, approval),
    )


def inconsistent_confirmation(execution, approval):
    return or_(
        *(
            and_(
                approval.execution_status == state,
                ~confirmed_reconciliation(execution, approval, state),
            )
            for state in CONFIRMED_STATES
        )
    )


def valid_confirmation(db, approval):
    """Non-confirmed approval states make no terminal assertion to validate."""
    state = approval.execution_status
    if state not in CONFIRMED_STATES:
        return True
    return bool(
        db.scalar(
            select(confirmed_reconciliation(ActionExecution, Approval, state))
            .select_from(Approval)
            .outerjoin(
                ActionExecution,
                ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
            )
            .where(Approval.id == approval.id)
        )
    )


def valid_history(db, approval, execution):
    """Verify existing assertion history under the caller's lifecycle lock."""
    return not db.scalar(
        select(inconsistent_history(ActionExecution, Approval))
        .select_from(Approval)
        .join(
            ActionExecution,
            ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
        )
        .where(Approval.id == approval.id, ActionExecution.id == execution.id)
    )
