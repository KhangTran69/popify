"""Read-only retention inventory: counts and ages, never customer content."""

import argparse
import json
import sys
from datetime import timedelta

from sqlalchemy import String, case, cast, func, literal, select
from sqlalchemy.exc import SQLAlchemyError

from app.db import SessionLocal, configure_monitor_transaction
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    LoginBucket,
    OperatorAccount,
    OperatorSession,
    Order,
    utcnow,
)
from app.privacy import minimized_order_payload
from scripts.single_store_review import inspect_scope

MAX_PAYLOAD_ROWS = 50_000
MAX_PAYLOAD_CHARACTERS = 8_000_000


def _aged_evidence(db, cutoff):
    order_link = (
        select(Audit.id)
        .join(
            Order,
            (Audit.details["order_id"].as_string() == cast(Order.id, String))
            & (Order.shop_domain == Delivery.shop_domain),
        )
        .where(
            Audit.entity_type == "delivery",
            Audit.entity_id == Delivery.id,
            Audit.event == "delivery_processed",
            Audit.correlation_id == Delivery.webhook_id,
        )
        .correlate(Delivery)
        .exists()
    )
    aged_deliveries, linked = db.execute(
        select(func.count(), func.count().filter(Delivery.status == "processed", order_link))
        .select_from(Delivery)
        .where(Delivery.received_at < cutoff)
    ).one()

    case_approvals = select(Approval.id).where(
        Approval.subject_type == "case", Approval.subject_id == Case.id
    )
    with_reconciliation = (
        case_approvals.join(
            ExecutionReconciliation, ExecutionReconciliation.approval_id == Approval.id
        )
        .correlate(Case)
        .exists()
    )
    with_execution = (
        case_approvals.join(
            ActionExecution,
            ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
        )
        .correlate(Case)
        .exists()
    )
    evidence = case(
        (with_reconciliation, "with_reconciliation"),
        (with_execution, "with_execution_without_reconciliation"),
        (
            case_approvals.correlate(Case).exists(),
            "with_approval_without_execution_or_reconciliation",
        ),
        else_="without_recorded_approval",
    )
    support_counts = dict.fromkeys(
        (
            "with_reconciliation",
            "with_execution_without_reconciliation",
            "with_approval_without_execution_or_reconciliation",
            "without_recorded_approval",
        ),
        0,
    )
    for cohort, count in db.execute(
        select(evidence, func.count())
        .select_from(Case)
        .where(Case.created_at < cutoff)
        .group_by(evidence)
    ):
        support_counts[cohort] = count
    return {
        "deliveries": {
            "with_recorded_order_link": linked,
            "without_recorded_order_link": aged_deliveries - linked,
        },
        "support_cases": support_counts,
    }


def aged_active_work(db, cutoff):
    """Age alone never makes pending work or unresolved execution disposable."""
    result = {}
    for name, model, timestamp, pending in (
        ("deliveries", Delivery, Delivery.received_at, Delivery.status != "processed"),
        ("support_cases", Case, Case.created_at, Case.status != "resolved_mock"),
        (
            "approval_snapshots",
            Approval,
            Approval.created_at,
            (Approval.status == "pending")
            | Approval.execution_status.in_(
                (
                    "queued",
                    "retryable",
                    "failed",
                    "exhausted",
                    "ambiguous",
                    "disputed",
                    "evidence_changed",
                    "blocked_prior_outcome",
                    "invalid_action",
                )
            ),
        ),
        (
            "action_executions",
            ActionExecution,
            ActionExecution.created_at,
            ActionExecution.state != "succeeded",
        ),
    ):
        result[name] = db.scalar(
            select(func.count()).select_from(model).where(timestamp < cutoff, pending)
        )
    return result


def payload_shape_inventory(db):
    """Bounded, identifier-free inventory of historical order payload shapes.

    Run inside the same read-only snapshot as the age and evidence counts.
    No data is rewritten or interpreted as eligible for deletion.
    """
    result = {}
    for name, model in (("deliveries", Delivery), ("orders", Order)):
        length = func.length(cast(model.payload, String))
        count, characters = db.execute(
            select(func.count(), func.coalesce(func.sum(length), 0)).select_from(model)
        ).one()
        if count > MAX_PAYLOAD_ROWS or characters > MAX_PAYLOAD_CHARACTERS:
            raise ValueError("Payload inventory exceeds the bounded review scope")
        counts = {"empty": 0, "minimized": 0, "excluded_fields": 0, "invalid": 0}
        observed = 0
        for payload in db.scalars(
            select(model.payload).execution_options(yield_per=100)
        ):
            observed += 1
            if observed > count:
                raise ValueError("Payload inventory changed during review")
            if not isinstance(payload, dict):
                counts["invalid"] += 1
                continue
            if not payload:
                counts["empty"] += 1
                continue
            try:
                minimized = minimized_order_payload(payload)
            except (TypeError, ValueError, UnicodeError):
                counts["invalid"] += 1
                continue
            counts["minimized" if minimized == payload else "excluded_fields"] += 1
        if observed != count:
            raise ValueError("Payload inventory changed during review")
        result[name] = counts
    return result


def inventory(db, days, *, check_payloads=False):
    configure_monitor_transaction(db)
    now = utcnow()
    cutoff = now - timedelta(days=days)
    result = {"older_than_days": days, "records": {}}
    for name, model, timestamp in [
        ("deliveries", Delivery, Delivery.received_at),
        ("orders", Order, Order.created_at),
        ("support_cases", Case, Case.created_at),
        ("approval_snapshots", Approval, Approval.created_at),
        ("audit_events", Audit, Audit.created_at),
        ("action_executions", ActionExecution, ActionExecution.created_at),
        ("execution_reconciliations", ExecutionReconciliation, ExecutionReconciliation.created_at),
    ]:
        total, old = db.execute(
            select(func.count(), func.count().filter(timestamp < cutoff)).select_from(model)
        ).one()
        result["records"][name] = {"total": total, "older_than_threshold": old}
    result["orders_with_email"] = db.scalar(
        select(func.count()).select_from(Order).where(Order.email.is_not(None))
    )
    result["support_cases_with_email"] = db.scalar(
        select(func.count()).select_from(Case).where(Case.customer_email.is_not(None))
    )
    result["aged_evidence"] = _aged_evidence(db, cutoff)
    result["aged_active_work"] = aged_active_work(db, cutoff)
    result["single_store_scope"] = inspect_scope(db)
    if check_payloads:
        result["payload_shape"] = payload_shape_inventory(db)
    result["business_deletion_authorized"] = False
    result["authentication_artifacts"] = {
        name: db.scalar(select(func.count()).select_from(model).where(model.expires_at <= now))
        for name, model in (
            ("expired_sessions", OperatorSession),
            ("expired_login_buckets", LoginBucket),
        )
    }
    result["operator_accounts"] = db.scalar(select(func.count()).select_from(OperatorAccount))
    result["note"] = (
        "Evidence counts describe recorded links only. A missing link does not authorize deletion. "
        "Review approval evidence, replay requirements and legal retention before taking action."
    )
    return result


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=int, required=True)
    parser.add_argument("--check-payloads", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.older_than_days <= 36500:
        parser.error("Threshold must be between 1 and 36500 days.")
    try:
        with SessionLocal() as db:
            report = inventory(db, args.older_than_days, check_payloads=args.check_payloads)
    except (SQLAlchemyError, ValueError):
        print(
            "Privacy inventory unavailable. Check database readiness and try again.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
