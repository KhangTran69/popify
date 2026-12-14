"""Interpret terminal approval claims using their persisted execution record."""

from sqlalchemy import String, cast, literal, or_, select

from app.models import ActionExecution, Approval, Audit

TERMINAL_CLAIMS = (
    "succeeded",
    "ambiguous",
    "disputed",
    "reconciled_completed",
    "reconciled_not_executed",
)
ATTEMPT_EVENTS = (
    "action_attempt_prepared",
    "action_execution_succeeded",
    "action_execution_ambiguous",
    "action_execution_retryable",
    "action_execution_exhausted",
    "execution_outcome_reconciled",
)


def missing_execution_claim(execution, approval):
    """A lost execution row is not proof of nonexecution, even after a status change."""
    attempted = (
        select(Audit.id)
        .where(
            Audit.entity_type == "approval",
            Audit.entity_id == approval.id,
            Audit.event.in_(ATTEMPT_EVENTS),
        )
        .correlate(approval)
        .exists()
    )
    return execution.id.is_(None) & (approval.execution_status.in_(TERMINAL_CLAIMS) | attempted)


def missing_execution_query(approval=Approval):
    return (
        select(approval)
        .outerjoin(
            ActionExecution,
            ActionExecution.idempotency_key == literal("approval:") + cast(approval.id, String),
        )
        .where(missing_execution_claim(ActionExecution, approval))
    )


def own_missing_execution(db, approval):
    return db.scalar(missing_execution_query().where(Approval.id == approval.id)) is not None


def prior_missing_execution(db, approval):
    return db.scalar(
        missing_execution_query()
        .where(
            Approval.subject_type == approval.subject_type,
            Approval.subject_id == approval.subject_id,
            Approval.id != approval.id,
        )
        .order_by(Approval.id.desc())
        .limit(1)
    )


def terminal_execution_conflict(execution, approval):
    """Terminal claims and append-only outcome events cannot be downgraded to retryable."""

    def recorded(state):
        return (
            select(Audit.id)
            .where(
                Audit.entity_type == "approval",
                Audit.entity_id == approval.id,
                Audit.event == "action_execution_" + state,
            )
            .correlate(approval)
            .exists()
        )

    return execution.id.is_not(None) & or_(
        (approval.execution_status == "succeeded") & (execution.state != "succeeded"),
        approval.execution_status.in_(
            ("ambiguous", "disputed", "reconciled_completed", "reconciled_not_executed")
        )
        & (execution.state != "ambiguous"),
        recorded("succeeded") & (execution.state != "succeeded"),
        recorded("ambiguous") & (execution.state != "ambiguous"),
    )


def own_execution_conflict(db, approval):
    return bool(
        db.scalar(
            select(terminal_execution_conflict(ActionExecution, Approval))
            .select_from(Approval)
            .outerjoin(
                ActionExecution,
                ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
            )
            .where(Approval.id == approval.id)
        )
    )


def approval_outcome_issue(approval, execution):
    if approval.status == "rejected" and execution is not None:
        return "rejected_with_execution"
    if approval.execution_status == "succeeded" and (
        approval.status != "approved" or execution is None or execution.state != "succeeded"
    ):
        return "success_without_execution"
    return None
