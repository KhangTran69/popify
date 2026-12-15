"""Read-only consistency checks for recorded reconciliation assertions.

The operator assertion remains distinct from an execution result. A terminal
assertion cannot release another action if its persisted chain or audit differs.
"""

from sqlalchemy import String, and_, cast, exists, func, literal, or_, select
from sqlalchemy.orm import aliased

from app.models import ActionExecution, Approval, Audit, ExecutionReconciliation
from app.outcome import terminal_execution_conflict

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
    invalid_row = exists(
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

    # The reverse direction matters when the latest assertion row disappears
    # but its append-only audit remains. An older nonexecution conclusion must
    # never regain authority merely because the newer assertion is absent.
    event = aliased(Audit)
    assertion = aliased(ExecutionReconciliation)
    corresponding_row = exists(
        select(1)
        .select_from(assertion)
        .where(
            assertion.approval_id == approval.id,
            assertion.action_execution_id == execution.id,
            assertion.revision == event.details["revision"].as_integer(),
            assertion.action_execution_id == event.details["execution_id"].as_integer(),
        )
        .correlate(approval, execution, event)
    )
    orphaned_audit = exists(
        select(1)
        .select_from(event)
        .where(
            event.entity_type == "approval",
            event.entity_id == approval.id,
            event.event == "execution_outcome_reconciled",
            ~corresponding_row,
        )
        .correlate(approval, execution)
    )
    return or_(invalid_row, orphaned_audit)


def execution_contract_matches(execution, approval):
    """Keep legacy absent metadata compatible, but reject recorded contradictions."""
    return and_(
        or_(
            execution.proposed_action.is_(None),
            execution.proposed_action.is_not_distinct_from(approval.proposed_action),
        ),
        or_(
            execution.evidence_hash.is_(None),
            execution.evidence_hash.is_not_distinct_from(approval.evidence_hash),
        ),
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
        execution_contract_matches(execution, approval),
        ~terminal_execution_conflict(execution, approval),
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
        ),
        and_(
            approval.execution_status.in_(("ambiguous", "disputed")),
            execution.id.is_not(None),
            or_(
                execution.state != "ambiguous",
                ~execution_contract_matches(execution, approval),
                terminal_execution_conflict(execution, approval),
                inconsistent_history(execution, approval),
            ),
        ),
    )


def valid_confirmation(db, approval):
    """Verify reconciled claims and the integrity of available uncertain execution records."""
    state = approval.execution_status
    if state not in CONFIRMED_STATES and state not in ("ambiguous", "disputed"):
        return True
    return not bool(
        db.scalar(
            select(inconsistent_confirmation(ActionExecution, Approval))
            .select_from(Approval)
            .outerjoin(
                ActionExecution,
                ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
            )
            .where(Approval.id == approval.id)
        )
    )


def valid_history(db, approval, execution):
    """Verify the execution contract and assertion history under the lifecycle lock."""
    return bool(
        db.scalar(
            select(
                and_(
                    execution_contract_matches(ActionExecution, Approval),
                    ~terminal_execution_conflict(ActionExecution, Approval),
                    ~inconsistent_history(ActionExecution, Approval),
                )
            )
            .select_from(Approval)
            .join(
                ActionExecution,
                ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
            )
            .where(Approval.id == approval.id, ActionExecution.id == execution.id)
        )
    )
