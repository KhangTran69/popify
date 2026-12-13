"""Shared recovery query and presentation rules for dashboard and workspace."""

from math import ceil

from sqlalchemy import String, case, cast, exists, func, literal, or_, select, union_all
from sqlalchemy.orm import aliased

from app.models import ActionExecution, Approval, Case, Delivery, utcnow
from app.outcome import missing_execution_claim, terminal_execution_conflict
from app.reconciliation_guard import confirmed_reconciliation, inconsistent_confirmation
from app.store_scope import approval_scope_blocked, case_scope_condition, stored_order_scope_blocked

RECOVERY_CATEGORIES = (
    "pending",
    "waiting",
    "eligible",
    "exhausted",
    "stale",
    "uncertain",
    "blocked",
)
RECOVERY_PRIORITY = {
    "uncertain": 0,
    "pending": 1,
    "stale": 2,
    "eligible": 3,
    "exhausted": 4,
    "blocked": 5,
    "waiting": 6,
}


def _approval_category(now, prior_terminal, inconsistent, started, scope_blocked):
    return case(
        (inconsistent, "blocked"),
        (started, "uncertain"),
        (Approval.execution_status.in_(["ambiguous", "disputed"]), "uncertain"),
        (
            Approval.execution_status.in_(
                ["invalid_action", "blocked_prior_outcome", "superseded", "reconciled_not_executed"]
            ),
            "blocked",
        ),
        (prior_terminal, "blocked"),
        (scope_blocked, "blocked"),
        (Approval.status == "pending", "pending"),
        (Approval.execution_status == "exhausted", "exhausted"),
        (Approval.execution_status == "evidence_changed", "stale"),
        (Approval.next_attempt_at > now, "waiting"),
        else_="eligible",
    )


def _work_category(model, now, scope_blocked):
    return case(
        (scope_blocked, "blocked"),
        (model.status == "exhausted", "exhausted"),
        (model.next_attempt_at > now, "waiting"),
        else_="eligible",
    )


def recovery_union(now=None):
    now = now or utcnow()
    prior_revision = aliased(Approval)
    own_execution = aliased(ActionExecution)
    started = own_execution.state == "started"
    inconsistent = or_(
        (Approval.status == "rejected") & own_execution.id.is_not(None),
        inconsistent_confirmation(own_execution, Approval),
        terminal_execution_conflict(own_execution, Approval),
        missing_execution_claim(own_execution, Approval)
        & ~Approval.execution_status.in_(("ambiguous", "disputed")),
        (Approval.execution_status == "succeeded")
        & or_(
            Approval.status != "approved",
            own_execution.id.is_(None),
            own_execution.state != "succeeded",
        ),
    )
    missing_prior = aliased(Approval)
    missing_execution = aliased(ActionExecution)
    prior_missing = exists(
        select(1)
        .select_from(missing_prior)
        .outerjoin(
            missing_execution,
            missing_execution.idempotency_key
            == literal("approval:") + cast(missing_prior.id, String),
        )
        .where(
            missing_prior.subject_type == Approval.subject_type,
            missing_prior.subject_id == Approval.subject_id,
            missing_prior.id != Approval.id,
            missing_execution_claim(missing_execution, missing_prior),
        )
        .correlate(Approval)
    )
    has_prior_terminal = prior_missing | exists(
        select(1)
        .select_from(ActionExecution)
        .join(
            prior_revision,
            ActionExecution.idempotency_key
            == literal("approval:") + cast(prior_revision.id, String),
        )
        .where(
            prior_revision.subject_type == Approval.subject_type,
            prior_revision.subject_id == Approval.subject_id,
            prior_revision.id != Approval.id,
            or_(
                terminal_execution_conflict(ActionExecution, prior_revision),
                (
                    ActionExecution.state.in_(["started", "succeeded", "ambiguous"])
                    & ~confirmed_reconciliation(
                        ActionExecution, prior_revision, "reconciled_not_executed"
                    )
                ),
            ),
        )
        .correlate(Approval)
    )
    approval_blocked = approval_scope_blocked()
    case_blocked = ~case_scope_condition()
    delivery_blocked = stored_order_scope_blocked(Delivery)
    scope_reason = literal("Selected-store scope is unverified or mismatched; preserve the record.")
    approvals = (
        select(
            literal("approval").label("source"),
            Approval.id.label("record_id"),
            (
                literal("Approval #")
                + cast(Approval.id, String)
                + literal(" · ")
                + Approval.proposed_action
            ).label("label"),
            case(
                (
                    inconsistent,
                    literal(
                        "Decision and execution records disagree; investigate before reporting an outcome."
                    ),
                ),
                (
                    started,
                    literal("An attempt checkpoint has no terminal outcome; do not retry."),
                ),
                (
                    Approval.execution_status.in_(["ambiguous", "disputed"]),
                    func.coalesce(
                        Approval.failure_detail, literal("The execution outcome needs review")
                    ),
                ),
                (
                    has_prior_terminal,
                    literal(
                        "A related execution prevents this revision from acting; inspect its record."
                    ),
                ),
                (approval_blocked, scope_reason),
                else_=func.coalesce(
                    Approval.failure_detail, literal("Human decision or action recovery required")
                ),
            ).label("reason"),
            case((started, "started"), else_=Approval.execution_status).label("raw_state"),
            Approval.attempts.label("attempts"),
            Approval.next_attempt_at.label("next_attempt_at"),
            Approval.created_at.label("occurred_at"),
            _approval_category(
                now, has_prior_terminal, inconsistent, started, approval_blocked
            ).label("category"),
            has_prior_terminal.label("prior_terminal"),
            inconsistent.label("inconsistent"),
            approval_blocked.label("scope_blocked"),
        )
        .outerjoin(
            own_execution,
            own_execution.idempotency_key == literal("approval:") + cast(Approval.id, String),
        )
        .where(
            or_(
                Approval.replacement_approval_id.is_(None),
                Approval.execution_status.in_(["ambiguous", "disputed"]),
                started,
                inconsistent,
            ),
            or_(
                Approval.status == "pending",
                started,
                Approval.execution_status.in_(
                    [
                        "failed",
                        "queued",
                        "retryable",
                        "exhausted",
                        "ambiguous",
                        "disputed",
                        "evidence_changed",
                        "invalid_action",
                        "blocked_prior_outcome",
                        "superseded",
                        "reconciled_not_executed",
                    ]
                ),
                inconsistent,
            ),
        )
    )
    cases = select(
        literal("case").label("source"),
        Case.id.label("record_id"),
        (literal("Support case #") + cast(Case.id, String)).label("label"),
        case(
            (case_blocked, scope_reason),
            else_=func.coalesce(
                Case.failure_detail, literal("Support triage needs another attempt")
            ),
        ).label("reason"),
        Case.status.label("raw_state"),
        Case.attempts.label("attempts"),
        Case.next_attempt_at.label("next_attempt_at"),
        Case.created_at.label("occurred_at"),
        _work_category(Case, now, case_blocked).label("category"),
        literal(False).label("prior_terminal"),
        literal(False).label("inconsistent"),
        case_blocked.label("scope_blocked"),
    ).where(
        or_(
            Case.status.in_(["failed", "exhausted"]),
            (Case.status == "queued") & or_(Case.attempts > 0, case_blocked),
        )
    )
    deliveries = select(
        literal("delivery").label("source"),
        Delivery.id.label("record_id"),
        (literal("Delivery · ") + Delivery.webhook_id).label("label"),
        case(
            (delivery_blocked, scope_reason),
            else_=func.coalesce(Delivery.error, literal("Order intake needs another attempt")),
        ).label("reason"),
        Delivery.status.label("raw_state"),
        Delivery.attempts.label("attempts"),
        Delivery.next_attempt_at.label("next_attempt_at"),
        Delivery.received_at.label("occurred_at"),
        _work_category(Delivery, now, delivery_blocked).label("category"),
        literal(False).label("prior_terminal"),
        literal(False).label("inconsistent"),
        delivery_blocked.label("scope_blocked"),
    ).where(
        or_(
            Delivery.status.in_(["failed", "exhausted"]),
            (Delivery.status == "received") & or_(Delivery.attempts > 0, delivery_blocked),
        )
    )
    return union_all(approvals, cases, deliveries).subquery()


def recovery_counts(db, now=None):
    view = recovery_union(now)
    rows = db.execute(select(view.c.category, func.count()).group_by(view.c.category)).all()
    result = dict.fromkeys(RECOVERY_CATEGORIES, 0)
    result.update(dict(rows))
    result["total"] = sum(result.values())
    return result


def recovery_page(db, category="", q="", page=1, per_page=12, now=None):
    view = recovery_union(now)
    conditions = []
    if category in RECOVERY_CATEGORIES:
        conditions.append(view.c.category == category)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        conditions.append(
            or_(
                view.c.label.ilike(pattern, escape="\\"),
                view.c.reason.ilike(pattern, escape="\\"),
                view.c.raw_state.ilike(pattern, escape="\\"),
            )
        )
    total = db.scalar(select(func.count()).select_from(view).where(*conditions)) or 0
    pages = max(1, ceil(total / per_page))
    page = min(page, pages)
    rows = (
        db.execute(
            select(view)
            .where(*conditions)
            .order_by(
                case(
                    *[
                        (view.c.category == name, priority)
                        for name, priority in RECOVERY_PRIORITY.items()
                    ],
                    else_=99,
                ),
                view.c.occurred_at.asc(),
                view.c.source.asc(),
                view.c.record_id.asc(),
            )
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        .mappings()
        .all()
    )
    return [recovery_item(dict(row)) for row in rows], total, page, pages


def recovery_item(row):
    source = row["source"]
    row["url"] = (
        f"/{'approvals' if source == 'approval' else 'cases' if source == 'case' else 'deliveries'}/{row['record_id']}"
    )
    row["next_action"] = (
        "Inspect the related execution; this revision cannot act"
        if row.get("prior_terminal") and row["category"] != "uncertain" and not row["inconsistent"]
        else {
            "pending": "Review evidence and decide",
            "waiting": "Wait for the recorded retry deadline",
            "eligible": "Open the record and queue or run the retry",
            "exhausted": "Inspect attempts and authorize manual recovery",
            "stale": "Compare current facts and check replacement eligibility",
            "uncertain": (
                "Wait for the worker to finish or quarantine this attempt; do not retry"
                if row["raw_state"] == "started"
                else "Reconcile the outcome; retry remains blocked"
            ),
            "blocked": (
                "Investigate conflicting persisted outcome records"
                if row["inconsistent"]
                else "Review selected-store evidence with the maintainer; do not retry"
                if row["scope_blocked"]
                else "Correct the action contract before reprocessing"
                if row["raw_state"] == "invalid_action"
                else "Create a fresh pending approval from current facts"
                if row["raw_state"] == "reconciled_not_executed"
                else "Reconcile the linked revision before taking further action"
            ),
        }[row["category"]]
    )
    return row
