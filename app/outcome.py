"""Interpret terminal approval claims using their persisted execution record."""

from sqlalchemy import String, and_, cast, literal, or_, select
from sqlalchemy.orm import aliased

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


def unmatched_preparation(execution, approval):
    """A committed preparation cannot become retryable without an attempt outcome."""
    prepared = aliased(Audit)
    result = aliased(Audit)
    attempt = prepared.details["attempt"].as_integer()
    completed = (
        select(result.id)
        .where(
            result.entity_type == "approval",
            result.entity_id == prepared.entity_id,
            result.event.in_(
                (
                    "action_execution_succeeded",
                    "action_execution_ambiguous",
                    "action_execution_retryable",
                    "action_execution_exhausted",
                )
            ),
            result.details["attempt"].as_integer() == attempt,
            result.id > prepared.id,
            # Only an outcome for the prepared contract can establish safe
            # nonexecution. Quarantine events deliberately lack contract
            # metadata and can establish uncertainty, never retry authority.
            or_(
                result.event.in_(("action_execution_succeeded", "action_execution_ambiguous")),
                and_(
                    prepared.details["action"].as_string().is_not(None),
                    prepared.details["evidence_hash"].as_string().is_not(None),
                    result.details["action"].as_string() == prepared.details["action"].as_string(),
                    result.details["evidence_hash"].as_string()
                    == prepared.details["evidence_hash"].as_string(),
                ),
            ),
        )
        .correlate(prepared)
        .exists()
    )
    return (
        select(prepared.id)
        .where(
            prepared.entity_type == "approval",
            prepared.entity_id == approval.id,
            prepared.event == "action_attempt_prepared",
            # The current started attempt is allowed to finish or be quarantined
            # under its existing lifecycle lock. A lost older attempt is not.
            or_(execution.state != "started", attempt.is_distinct_from(execution.attempts)),
            ~completed,
        )
        .correlate(execution, approval)
        .exists()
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

    reconciled = (
        select(Audit.id)
        .where(
            Audit.entity_type == "approval",
            Audit.entity_id == approval.id,
            Audit.event == "execution_outcome_reconciled",
        )
        .correlate(approval)
        .exists()
    )
    return execution.id.is_not(None) & or_(
        reconciled & (execution.state != "ambiguous"),
        (approval.execution_status == "succeeded") & (execution.state != "succeeded"),
        approval.execution_status.in_(
            ("ambiguous", "disputed", "reconciled_completed", "reconciled_not_executed")
        )
        & (execution.state != "ambiguous"),
        recorded("succeeded") & (execution.state != "succeeded"),
        recorded("ambiguous") & (execution.state != "ambiguous"),
        unmatched_preparation(execution, approval),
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
