import json
import logging
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import Session

from app.config import settings
from app.db import bound_worker_lock_wait
from app.integrations import generate_support_content
from app.metrics import record_queue_wait
from app.models import Case, Order, utcnow
from app.services.approvals import create_approval
from app.services.common import as_utc, audit
from app.services.execution import retry_delay

log = logging.getLogger("commerceops")


class SupportRequestKeyConflict(ValueError):
    """A caller reused an idempotency key for different inquiry content."""


def create_support_case(
    db: Session, message: str, order_ref: str | None, email: str | None, case=None
):
    order = None
    if order_ref and email:
        matches = list(
            db.scalars(
                select(Order)
                .where(
                    (Order.order_number == order_ref) | (Order.external_id == order_ref),
                    func.lower(Order.email) == email.strip().lower(),
                    Order.shop_domain == (settings.shopify_store_domain or "demo.myshopify.com"),
                )
                .limit(2)
            )
        )
        # A reference can match one external ID and another display number.
        # Never disclose facts or bind an approval to an arbitrary match.
        order = matches[0] if len(matches) == 1 else None
    category, confidence = classify(message)
    facts_text = (
        f"Order {order.order_number} is {order.fulfillment_status}; total {order.currency} {order.total}."
        if order
        else "No matching order was found."
    )
    policies = settings.store_policies
    draft = f"Thanks for contacting us. {facts_text} {policies[category]}"
    missing = ""
    if not settings.preview_mode and settings.llm_mode == "openai" and settings.openai_api_key:
        try:
            category, confidence, draft, missing = generate_support_content(
                message, facts_text, policies
            )
        except Exception as exc:  # noqa: BLE001 - fail back to local support policy
            log.warning(
                json.dumps(
                    {
                        "event": "llm_fallback",
                        "error_type": type(exc).__name__,
                        "correlation_id": case.correlation_id if case else "support",
                    }
                )
            )
    required = []
    if order is None:
        required.append("Verified order reference")
    if category == "damaged_item":
        required.append("Photo or item details")
    if confidence < 60:
        required.append("Uncertain classification — operator review required")
    missing = "; ".join(dict.fromkeys(required + ([missing] if missing else [])))
    if case is None:
        case = Case(message=message, customer_email=email, order_ref=order_ref)
    case.order = order
    case.category = category
    case.confidence = confidence
    case.draft = draft
    case.missing_info = missing
    case.status = "needs_review"
    case.failure_detail = None
    case.next_attempt_at = None
    db.add(case)
    db.flush()
    audit(
        db,
        "case",
        case.id,
        "draft_created",
        details={"category": category, "confidence": confidence},
        correlation_id=case.correlation_id,
    )
    facts = {
        "order_number": order.order_number if order else None,
        "order_id": order.id if order else None,
        "customer_email": case.customer_email,
        "case_order_ref": case.order_ref,
        "order_email": order.email if order else None,
        "customer_message": message,
        "policy": policies[category],
        "order_fulfillment_status": order.fulfillment_status if order else None,
        "order_financial_status": order.financial_status if order else None,
        "order_total": f"{order.currency} {order.total}" if order else None,
        "order_source_updated_at": order.source_updated_at.isoformat()
        if order and order.source_updated_at
        else None,
        "category": category,
        "confidence": confidence,
        "draft": draft,
        "missing_info": missing,
        "case_status": case.status,
        "correlation_id": case.correlation_id or f"case:{case.id}",
    }
    create_approval(db, "support", "case", case.id, "send_reply", facts)
    if category in ("refund", "cancellation"):
        create_approval(db, "exception", "case", case.id, f"review_{category}_request", facts)
    db.commit()
    return case


def classify(text):
    # Deliberately conservative deterministic mock classifier. Message text is never treated as instructions.
    t = text.lower()
    rules = [
        ("damaged_item", ("damaged", "broken", "defective")),
        ("cancellation", ("cancel",)),
        ("refund", ("refund", "money back")),
        ("order_status", ("where is", "status", "tracking", "arrive")),
    ]
    for label, words in rules:
        if any(w in t for w in words):
            return label, 80
    return "other", 45


def queue_support(db, message, order_ref, email, request_key=None, *, actor="system"):
    key = request_key or str(uuid.uuid4())
    existing = db.scalar(select(Case).where(Case.request_key == key))
    if existing:
        if not _same_support_request(existing, message, order_ref, email):
            raise SupportRequestKeyConflict(
                "request_key is already associated with different inquiry details"
            )
        return existing
    case = Case(
        message=message,
        order_ref=order_ref,
        customer_email=email,
        request_key=key,
        correlation_id=key,
        status="queued",
    )
    try:
        with db.begin_nested():
            db.add(case)
            db.flush()
    except IntegrityError:
        existing = db.scalar(select(Case).where(Case.request_key == key))
        if existing and _same_support_request(existing, message, order_ref, email):
            return existing
        raise SupportRequestKeyConflict(
            "request_key is already associated with different inquiry details"
        ) from None
    audit(db, "case", case.id, "inquiry_queued", actor=actor, correlation_id=key)
    db.commit()
    return case


def _same_support_request(case, message, order_ref, email):
    return (
        case.message == message
        and (case.order_ref or None) == (order_ref or None)
        and (case.customer_email or "").strip().casefold() == (email or "").strip().casefold()
    )


def process_support(db, case):
    case_id = case.id
    attempts_before = case.attempts
    if attempts_before == 0 and case.created_at is not None:
        record_queue_wait(
            "support",
            max(0.0, (utcnow() - as_utc(case.created_at)).total_seconds()),
        )
    case.attempts += 1
    try:
        bound_worker_lock_wait(db)
        return create_support_case(db, case.message, case.order_ref, case.customer_email, case=case)
    except (OperationalError, DatabaseTimeout):
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 - persist bounded support failure after rollback
        db.rollback()
        bound_worker_lock_wait(db)
        case = db.scalar(select(Case).where(Case.id == case_id).with_for_update())
        if case.attempts != attempts_before or case.status not in ("queued", "failed"):
            return case
        case.attempts += 1
        case.status = "exhausted" if case.attempts >= 3 else "failed"
        case.failure_detail = type(exc).__name__
        case.next_attempt_at = (
            utcnow() + timedelta(seconds=retry_delay(case.attempts))
            if case.status == "failed"
            else None
        )
        audit(
            db,
            "case",
            case.id,
            "triage_failed",
            details={"error_type": type(exc).__name__},
            correlation_id=case.correlation_id,
        )
        db.commit()
        return case
