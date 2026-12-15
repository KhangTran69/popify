import hmac
import json
import logging
import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import Session

from app.config import settings
from app.db import bound_transaction_lock_wait, bound_worker_lock_wait
from app.integrations import external_classifier_allowed, generate_support_content
from app.metrics import record_queue_wait
from app.models import Case, utcnow
from app.services.approvals import create_approval, find_matching_order
from app.services.common import as_utc, audit
from app.services.execution import retry_delay
from app.store_scope import SCOPE_EVENT, case_scope_allowed, scope_digest, selected_store

log = logging.getLogger("commerceops")


class SupportRequestKeyConflict(ValueError):
    """A caller reused an idempotency key for different inquiry content."""


def create_support_case(
    db: Session, message: str, order_ref: str | None, email: str | None, case=None
):
    shop = selected_store()
    new_case = case is None
    if not new_case and not case_scope_allowed(db, case.id):
        raise ValueError("Inquiry is outside the selected store or lacks scope evidence")
    order = find_matching_order(db, order_ref, email, shop=shop)
    category, confidence = classify(message)
    facts_text = (
        f"Order {order.order_number} is {order.fulfillment_status}; total {order.currency} {order.total}."
        if order
        else "No matching order was found."
    )
    policies = settings.store_policies
    draft = f"Thanks for contacting us. {facts_text} {policies[category]}"
    missing = ""
    if external_classifier_allowed():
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
    if new_case:
        record_scope(db, case, shop)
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


def record_scope(db, case, shop):
    audit(
        db,
        "case",
        case.id,
        SCOPE_EVENT,
        details={"scope_digest": scope_digest(shop)},
        correlation_id=case.correlation_id,
    )


def queue_support(
    db, message, order_ref, email, request_key=None, *, actor="system", authorize_change=None
):
    bound_transaction_lock_wait(db)
    shop = selected_store()
    key = request_key or str(uuid.uuid4())
    existing = db.scalar(
        select(Case).where(Case.request_key == key).execution_options(populate_existing=True)
    )
    if existing:
        if not case_scope_allowed(db, existing.id) or not _same_support_request(
            existing, message, order_ref, email
        ):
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
        existing = db.scalar(
            select(Case).where(Case.request_key == key).execution_options(populate_existing=True)
        )
        if (
            existing
            and case_scope_allowed(db, existing.id)
            and _same_support_request(existing, message, order_ref, email)
        ):
            return existing
        raise SupportRequestKeyConflict(
            "request_key is already associated with different inquiry details"
        ) from None
    if authorize_change:
        authorize_change()
    record_scope(db, case, shop)
    audit(db, "case", case.id, "inquiry_queued", actor=actor, correlation_id=key)
    db.commit()
    return case


def _same_support_request(case, message, order_ref, email):
    return (
        case.message == message
        and (case.order_ref or None) == (order_ref or None)
        and (case.customer_email or "").strip().casefold() == (email or "").strip().casefold()
    )


def prepare_separate_support_key(db, message, order_ref, email, request_key):
    """A deliberately separate draft may be prepared only for a real conflict.

    Repeating the preparation with the same inquiry yields the same opaque
    key. It never creates a case, changes the old one, or queues any action.
    """
    existing = db.scalar(select(Case).where(Case.request_key == request_key))
    if (
        existing is None
        or not case_scope_allowed(db, existing.id)
        or _same_support_request(existing, message, order_ref, email)
    ):
        raise SupportRequestKeyConflict("There is no conflicting saved inquiry to separate.")
    material = json.dumps(
        [request_key, message, order_ref or None, (email or "").strip().casefold()],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    digest = hmac.digest(
        settings.app_secret.encode("utf-8"),
        b"popify-support-separate-draft-v1\0" + material,
        "sha256",
    ).hex()
    return "separate-" + digest


def process_support(db, case):
    case_id = case.id
    bound_worker_lock_wait(db)
    case = db.scalar(
        select(Case)
        .where(Case.id == case_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if case is None:
        raise LookupError("Inquiry no longer exists")
    if (
        case.status not in ("queued", "failed")
        or not case_scope_allowed(db, case_id)
        or (case.next_attempt_at and as_utc(case.next_attempt_at) > utcnow())
    ):
        return case
    attempts_before = case.attempts
    first_wait = (
        (utcnow() - as_utc(case.created_at)).total_seconds()
        if attempts_before == 0 and case.created_at is not None
        else None
    )
    case.attempts += 1
    try:
        bound_worker_lock_wait(db)
        case = create_support_case(db, case.message, case.order_ref, case.customer_email, case=case)
    except (OperationalError, DatabaseTimeout):
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 - persist bounded support failure after rollback
        db.rollback()
        bound_worker_lock_wait(db)
        case = db.scalar(
            select(Case)
            .where(Case.id == case_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if case is None:
            raise LookupError("Inquiry no longer exists") from None
        if (
            case.attempts != attempts_before
            or case.status not in ("queued", "failed")
            or not case_scope_allowed(db, case_id)
            or (case.next_attempt_at and as_utc(case.next_attempt_at) > utcnow())
        ):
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
    if first_wait is not None:
        record_queue_wait("support", first_wait)
    return case
