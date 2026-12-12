"""Read-only aggregate inspection of the existing single-store data boundary.

This is not tenant isolation certification, a data migration, or permission to
enable another store. The configured allowlist remains unchanged.
"""

import argparse
import json
import sys

from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from app.config import canonical_shop_domain, settings
from app.db import SessionLocal, configure_monitor_transaction
from app.models import Approval, Case, Delivery, Order
from app.store_scope import case_scope_condition


def inspect_scope(db, selected_shop=None):
    configured = selected_shop if selected_shop is not None else settings.shopify_store_domain
    expected = canonical_shop_domain(configured or "demo.myshopify.com")

    def count(model, condition):
        return db.scalar(select(func.count()).select_from(model).where(condition)) or 0

    def outside(model):
        return or_(model.shop_domain.is_(None), model.shop_domain != expected)

    order_outside = count(Order, outside(Order))
    delivery_outside = count(Delivery, outside(Delivery))
    case_outside = db.scalar(
        select(func.count())
        .select_from(Case)
        .join(Order, Order.id == Case.order_id)
        .where(outside(Order))
    )
    case_dangling = db.scalar(
        select(func.count())
        .select_from(Case)
        .outerjoin(Order, Order.id == Case.order_id)
        .where(Case.order_id.is_not(None), Order.id.is_(None))
    )
    order_subject = select(Order.id).where(Order.id == Approval.subject_id).correlate(Approval)
    case_subject = select(Case.id).where(Case.id == Approval.subject_id).correlate(Approval)
    orphan = or_(
        (Approval.subject_type == "order") & ~order_subject.exists(),
        (Approval.subject_type == "case") & ~case_subject.exists(),
        ~Approval.subject_type.in_(("order", "case")),
    )
    approval_outside = or_(
        (Approval.subject_type == "order") & order_subject.where(outside(Order)).exists(),
        (Approval.subject_type == "case")
        & case_subject.join(Order, Order.id == Case.order_id).where(outside(Order)).exists(),
    )
    counts = {
        "orders_outside_selected_store": order_outside,
        "deliveries_outside_selected_store": delivery_outside,
        "cases_linked_outside_selected_store": case_outside,
        "cases_with_missing_linked_order": case_dangling,
        "approvals_outside_selected_store": count(Approval, approval_outside),
        "approvals_with_missing_or_invalid_subject": count(Approval, orphan),
    }
    blocked_cases = count(Case, ~case_scope_condition(configured))
    return {
        "scope": "single_store_aggregate_review",
        "selection": "configured_store" if configured else "demo_default",
        "status": "attention"
        if blocked_cases or any(counts.values())
        else "no_observed_scope_conflicts",
        "counts": counts,
        "support_scope_blocked_cases": blocked_cases,
        "tenant_isolation": "not_evaluated",
        "gate_decision": "not_evaluated",
    }


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        with SessionLocal() as db:
            configure_monitor_transaction(db)
            result = inspect_scope(db)
    except (SQLAlchemyError, ValueError):
        print(json.dumps({"status": "unavailable", "gate_decision": "not_evaluated"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] == "attention" else 0


if __name__ == "__main__":
    sys.exit(main())
