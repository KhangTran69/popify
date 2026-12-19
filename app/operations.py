"""Bounded operational summaries and actionable alerts without customer content."""

from math import ceil
from typing import Any, cast

from sqlalchemy import String, case, func, literal, or_, select
from sqlalchemy import cast as sql_cast

from app.config import settings
from app.identity import maintenance_status
from app.models import ActionExecution, Approval, Audit, Case, Delivery, Order, utcnow
from app.outcome import missing_execution_claim, terminal_execution_conflict
from app.reconciliation_guard import inconsistent_confirmation
from app.services import as_utc
from app.store_scope import approval_subject_missing, case_scope_condition

QUEUE_AGE_SECONDS = 120
WORKER_STALE_SECONDS = 180


def workflow_activity(db):
    """Read the latest poll, completion and failure from one database snapshot."""
    workflows = [(1, "Order intake"), (2, "Support triage"), (3, "Exceptions & actions")]
    events = ("work_completed", "work_failed", "poll_completed")
    # Keep the existing latest-by-ID ordering and indexed LIMIT probes, but
    # collect them in one statement so concurrent polls cannot split the view.
    latest_ids = [
        select(Audit.id)
        .where(
            Audit.entity_type == "workflow",
            Audit.entity_id == number,
            Audit.event == event,
        )
        .order_by(Audit.id.desc())
        .limit(1)
        .correlate(None)
        .scalar_subquery()
        for number, _label in workflows
        for event in events
    ]
    rows = db.scalars(select(Audit).where(or_(*(Audit.id == item for item in latest_ids)))).all()
    by_event = {(row.entity_id, row.event): row for row in rows}
    now = utcnow()
    result = []
    for number, label in workflows:
        success = by_event.get((number, "work_completed"))
        failure = by_event.get((number, "work_failed"))
        poll = by_event.get((number, "poll_completed"))
        last = max(
            (row for row in (success, failure, poll) if row is not None),
            key=lambda row: row.id,
            default=None,
        )
        recent = bool(
            last and 0 <= (now - as_utc(last.created_at)).total_seconds() < WORKER_STALE_SECONDS
        )
        result.append(
            {
                "number": number,
                "label": label,
                "last": last,
                "success": success,
                "failure": failure,
                "recent": recent,
                "success_timestamp_valid": bool(success and as_utc(success.created_at) <= now),
                "invalid_timestamps": sum(
                    as_utc(row.created_at) > now for row in (success, failure, poll) if row
                ),
            }
        )
    return result


def queue_summary(db):
    now = utcnow()
    result: dict[str, Any] = {}
    for label, model, pending, timestamp, exhausted in [
        (
            "orders",
            Delivery,
            Delivery.status.in_(["received", "failed"]),
            Delivery.received_at,
            Delivery.status == "exhausted",
        ),
        (
            "support",
            Case,
            Case.status.in_(["queued", "failed"]),
            Case.created_at,
            Case.status == "exhausted",
        ),
        (
            "actions",
            Approval,
            (Approval.status == "approved")
            & Approval.execution_status.in_(["queued", "retryable"]),
            Approval.decision_at,
            Approval.execution_status == "exhausted",
        ),
    ]:
        next_attempt_at = cast(Any, model).next_attempt_at
        due = or_(next_attempt_at.is_(None), next_attempt_at <= now)
        eligible_since = case((next_attempt_at > timestamp, next_attempt_at), else_=timestamp)
        # One statement per queue gives a consistent count/age snapshot under
        # PostgreSQL READ COMMITTED, including concurrent enqueue and drain.
        invalid_time = or_(timestamp.is_(None), timestamp > now)
        counts = db.execute(
            select(
                func.count().filter(pending),
                func.min(timestamp).filter(pending, ~invalid_time),
                func.count().filter(pending, due),
                func.min(eligible_since).filter(pending, due, ~invalid_time),
                func.count().filter(exhausted),
                func.min(next_attempt_at).filter(pending, ~due),
                func.count().filter(pending, invalid_time),
                func.count().filter(pending, due, invalid_time),
            ).select_from(model)
        ).one()
        total, oldest, due_count, oldest_due, exhausted_count, next_due, invalid, invalid_due = (
            counts
        )
        result[label] = {
            "queued": total,
            "invalid_timestamps": invalid,
            "invalid_due_timestamps": invalid_due,
            "oldest_seconds": max(0, int((now - as_utc(oldest)).total_seconds()))
            if oldest
            else None,
            "due": due_count,
            "scheduled": total - due_count,
            "oldest_due_seconds": max(0, int((now - as_utc(oldest_due)).total_seconds()))
            if oldest_due
            else None,
            "exhausted": exhausted_count,
            "next_scheduled_seconds": max(0, ceil((as_utc(next_due) - now).total_seconds()))
            if next_due
            else None,
        }
    result["uncertain_actions"] = (
        db.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.execution_status.in_(["ambiguous", "disputed", "blocked_prior_outcome"])
            )
        )
        or 0
    )
    result["started_executions"] = (
        db.scalar(
            select(func.count())
            .select_from(ActionExecution)
            .where(ActionExecution.state == "started")
        )
        or 0
    )
    result["inconsistent_reconciliations"] = (
        db.scalar(
            select(func.count())
            .select_from(Approval)
            .outerjoin(
                ActionExecution,
                ActionExecution.idempotency_key
                == literal("approval:") + sql_cast(Approval.id, String),
            )
            .where(inconsistent_confirmation(ActionExecution, Approval))
        )
        or 0
    )
    result["missing_execution_records"] = (
        db.scalar(
            select(func.count())
            .select_from(Approval)
            .outerjoin(
                ActionExecution,
                ActionExecution.idempotency_key
                == literal("approval:") + sql_cast(Approval.id, String),
            )
            .where(missing_execution_claim(ActionExecution, Approval))
        )
        or 0
    )
    result["contradictory_execution_records"] = (
        db.scalar(
            select(func.count())
            .select_from(Approval)
            .join(
                ActionExecution,
                ActionExecution.idempotency_key
                == literal("approval:") + sql_cast(Approval.id, String),
            )
            .where(terminal_execution_conflict(ActionExecution, Approval))
        )
        or 0
    )
    result["missing_approval_subjects"] = (
        db.scalar(select(func.count()).select_from(Approval).where(approval_subject_missing())) or 0
    )
    invalid_review_time = or_(Approval.created_at.is_(None), Approval.created_at > now)
    pending_count, oldest_pending, invalid_pending = db.execute(
        select(
            func.count(),
            func.min(Approval.created_at).filter(~invalid_review_time),
            func.count().filter(invalid_review_time),
        ).where(Approval.status == "pending", Approval.replacement_approval_id.is_(None))
    ).one()
    result["pending_review"] = {
        "count": pending_count,
        "invalid_timestamps": invalid_pending,
        "oldest_seconds": max(0, int((now - as_utc(oldest_pending)).total_seconds()))
        if oldest_pending
        else None,
    }
    return result


def operational_snapshot(db, *, preview=False):
    queues = queue_summary(db)
    workers = []
    alerts = []
    preserve_codes: list[str] = []

    def alert(code, severity, message, action):
        alerts.append({"code": code, "severity": severity, "message": message, "action": action})

    identity = maintenance_status(db, preview=preview)
    if identity["state"] == "disabled":
        preserve_codes.extend(("identity_maintenance_paused", "identity_maintenance_invalid"))
    elif identity["state"] == "unavailable":
        preserve_codes.append("identity_maintenance_paused")
        alert(
            "identity_maintenance_invalid",
            "critical",
            "Managed sign-in maintenance state cannot be verified.",
            "Use the trusted deployment terminal to investigate the saved decision and clock.",
        )
    elif identity["state"] == "paused":
        alert(
            "identity_maintenance_paused",
            "warning",
            "Managed operator sign-in is temporarily paused.",
            "Confirm the approved maintenance window and designated recovery owner.",
        )

    support_scope_conflict = (
        db.scalar(select(Case.id).where(~case_scope_condition()).limit(1)) is not None
    )
    if settings.shopify_store_domain:
        outside_scope = any(
            db.scalar(
                select(model.id).where(model.shop_domain != settings.shopify_store_domain).limit(1)
            )
            is not None
            for model in (Order, Delivery)
        )
    else:
        outside_scope = False
        # Removing the configured allowlist is not evidence that a known mismatch resolved.
        preserve_codes.append("selected_store_scope_conflict")
    if outside_scope or support_scope_conflict:
        alert(
            "selected_store_scope_conflict",
            "critical",
            "Saved order, receipt or inquiry has conflicting or missing selected-store evidence.",
            "Preserve the original records; review the selected store and data scope before processing.",
        )
    if queues["missing_approval_subjects"]:
        alert(
            "approval_subject_integrity_failed",
            "critical",
            "Saved approvals have missing or unsupported source records.",
            "Preserve decisions and execution history; ask a maintainer to investigate source integrity.",
        )
    for item in workflow_activity(db):
        last = item["last"]
        state = (
            "disabled"
            if preview
            else "stale"
            if not item["recent"]
            else "failed"
            if last.event == "work_failed"
            else "healthy"
        )
        failure_details = item["failure"].details if item["failure"] else {}
        last_failure_reason = (
            "Database lock wait exceeded"
            if isinstance(failure_details, dict)
            and failure_details.get("reason") == "database_lock_timeout"
            else None
        )
        workers.append(
            {
                "number": item["number"],
                "label": item["label"],
                "state": state,
                "recent_poll": item["recent"],
                "last_poll": as_utc(last.created_at).isoformat() if last else None,
                "last_success": as_utc(item["success"].created_at).isoformat()
                if item["success"]
                else None,
                "last_failure": as_utc(item["failure"].created_at).isoformat()
                if item["failure"]
                else None,
                "last_failure_reason": last_failure_reason,
            }
        )
        if state in ("stale", "disabled"):
            # An absent or invalid current poll cannot prove a known failure resolved.
            preserve_codes.append(f"worker_{item['number']}_failed")
        if state == "disabled":
            preserve_codes.append(f"worker_{item['number']}_stale")
        if state in ("stale", "failed"):
            alert(
                f"worker_{item['number']}_{state}",
                "warning",
                f"{item['label']} worker: {state}.",
                "Inspect private n8n execution logs and database connectivity before retrying.",
            )
    for name in ("orders", "support", "actions"):
        queue = queues[name]
        if queue["invalid_timestamps"]:
            alert(
                f"{name}_invalid_timestamps",
                "warning",
                f"{name.title()} has pending records with missing or future timestamps.",
                "Inspect database and application clocks and saved evidence before interpreting wait times.",
            )
            if queue["invalid_due_timestamps"]:
                preserve_codes.append(f"{name}_overdue")
        if (
            queue["oldest_due_seconds"] is not None
            and queue["oldest_due_seconds"] >= QUEUE_AGE_SECONDS
        ):
            alert(
                f"{name}_overdue",
                "warning",
                f"{name.title()} has eligible work waiting at least {QUEUE_AGE_SECONDS} seconds.",
                "Inspect queue and worker activity; preserve existing idempotency keys.",
            )
        if queue["exhausted"]:
            alert(
                f"{name}_exhausted",
                "warning",
                f"{name.title()} has exhausted work.",
                "Review recorded failures in Recovery before manually retrying.",
            )
    if queues["pending_review"]["invalid_timestamps"]:
        alert(
            "human_review_invalid_timestamps",
            "warning",
            "Pending human decisions have missing or future timestamps.",
            "Inspect saved review evidence and clocks; do not bypass review.",
        )
        preserve_codes.append("human_review_overdue")
    if (
        queues["pending_review"]["oldest_seconds"] is not None
        and queues["pending_review"]["oldest_seconds"] >= settings.human_review_alert_seconds
    ):
        alert(
            "human_review_overdue",
            "warning",
            "A human decision has exceeded the configured review threshold.",
            "Assign an authorized reviewer; do not bypass human approval to clear the queue.",
        )
    if queues["started_executions"]:
        alert(
            "started_execution_unresolved",
            "critical",
            "A persisted execution has no recorded terminal outcome.",
            "Inspect the original attempt and reconciliation evidence; never redispatch an unknown outcome.",
        )
    if queues["missing_execution_records"] or queues["contradictory_execution_records"]:
        alert(
            "execution_record_integrity_failed",
            "critical",
            "Saved approval or attempt evidence has a missing or contradictory execution record.",
            "Preserve the audit and decisions; investigate the record before any replay.",
        )
    if queues["inconsistent_reconciliations"]:
        alert(
            "reconciliation_integrity_failed",
            "critical",
            "Saved reconciliation evidence is missing or inconsistent.",
            "Preserve the original execution, assertions and audit; escalate to a maintainer.",
        )
    if queues["uncertain_actions"]:
        alert(
            "uncertain_actions",
            "critical",
            "Provider outcome requires reconciliation.",
            "Inspect saved evidence; never blindly replay an uncertain action.",
        )
    return {
        "observed_at": utcnow().isoformat(),
        "mode": "isolated_preview" if preview else "mock_actions",
        "queues": queues,
        "identity_maintenance": identity,
        "workers": workers,
        "alerts": alerts,
        "preserve_codes": preserve_codes,
        "status": "attention" if alerts else "healthy",
    }
