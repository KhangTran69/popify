"""Single-store inquiry intake binding using existing append-only audit evidence.

Legacy unbound inquiries remain usable only in the unconfigured development
mode. Explicit selection never guesses the store of a historical inquiry.
"""

import hashlib

from sqlalchemy import func, literal, or_, select

from app.config import canonical_shop_domain, settings
from app.models import Approval, Audit, Case, Order

SCOPE_EVENT = "support_scope_bound"


def selected_store(configured=None):
    configured = settings.shopify_store_domain if configured is None else configured
    return canonical_shop_domain(configured or "demo.myshopify.com")


def scope_digest(shop):
    return hashlib.sha256(b"popify-support-scope-v1\0" + shop.encode("ascii")).hexdigest()


def case_scope_condition(configured=None):
    """Use one indexed evidence record, not any matching historical assertion."""
    configured = settings.shopify_store_domain if configured is None else configured
    shop = selected_store(configured)
    binding = (
        select(Audit.id)
        .where(
            Audit.entity_type == "case",
            Audit.entity_id == Case.id,
            Audit.event == SCOPE_EVENT,
        )
        .correlate(Case)
    )
    count = binding.with_only_columns(func.count(Audit.id)).scalar_subquery()
    matching = binding.where(Audit.details["scope_digest"].as_string() == scope_digest(shop))
    linked = (
        select(Order.id)
        .where(Order.id == Case.order_id, Order.shop_domain == shop)
        .correlate(Case)
        .exists()
    )
    bound = (count == 1) & matching.exists() & or_(Case.order_id.is_(None), linked)
    return bound if configured else or_(bound, ~binding.exists())


def case_scope_allowed(db, case_id):
    return db.scalar(select(Case.id).where(Case.id == case_id, case_scope_condition())) is not None


def stored_order_scope_blocked(model):
    """Match the explicit selected-store guard for orders and receipts."""
    if not settings.shopify_store_domain:
        return literal(False)
    return model.shop_domain != settings.shopify_store_domain


def approval_subject_missing():
    """Identify missing or unsupported polymorphic sources without exposing IDs."""
    case_exists = select(Case.id).where(Case.id == Approval.subject_id).correlate(Approval).exists()
    order_exists = (
        select(Order.id).where(Order.id == Approval.subject_id).correlate(Approval).exists()
    )
    return or_(
        (Approval.subject_type == "case") & ~case_exists,
        (Approval.subject_type == "order") & ~order_exists,
        ~Approval.subject_type.in_(("case", "order")),
    )


def approval_scope_blocked():
    """Classify missing or mismatched subjects without rewriting historical decisions."""
    case_allowed = (
        select(Case.id)
        .where(Case.id == Approval.subject_id, case_scope_condition())
        .correlate(Approval)
        .exists()
    )
    order_allowed = (
        select(Order.id)
        .where(Order.id == Approval.subject_id, ~stored_order_scope_blocked(Order))
        .correlate(Approval)
        .exists()
    )
    return or_(
        (Approval.subject_type == "case") & ~case_allowed,
        (Approval.subject_type == "order") & ~order_allowed,
        ~Approval.subject_type.in_(("case", "order")),
    )
