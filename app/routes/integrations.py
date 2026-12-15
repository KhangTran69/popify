"""Shopify intake webhooks and n8n worker endpoints."""

import hashlib
import json
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import canonical_shop_domain, settings
from app.db import bound_transaction_lock_wait, bound_worker_lock_wait, get_db
from app.dispatch import notify
from app.intake_timing import mark
from app.integrations import reject_json_constant, unique_json_object
from app.models import Approval, Delivery, utcnow
from app.privacy import minimized_order_payload, valid_text_fields
from app.security import valid_worker_header
from app.services import (
    SupportRequestKeyConflict,
    audit,
    execute_approved,
    process_delivery,
    queue_support,
    verify_shopify,
)
from app.workers import (
    heartbeat,
    process_next_delivery,
    process_next_support,
    run_batch,
    scan_delayed_orders,
    worker_poll,
)

router = APIRouter()


async def webhook_body(request: Request):
    raw = await request.body()
    mark(request, "body_ready")
    return raw


def reject_ambiguous_shopify_headers(request: Request):
    for name in (
        "x-shopify-hmac-sha256",
        "x-shopify-webhook-id",
        "x-shopify-shop-domain",
        "x-shopify-topic",
        "x-shopify-event-id",
    ):
        if len(request.headers.getlist(name)) > 1:
            raise HTTPException(400, "Repeated Shopify header")


def acknowledge_existing_delivery(db, existing, *, shop, topic, event_id, payload):
    """A repeated delivery ID is an acknowledgement only for the same stored input."""
    try:
        same_payload = minimized_order_payload(existing.payload) == payload
    except (ValueError, TypeError, UnicodeError):
        same_payload = False
    if (
        existing.shop_domain.lower() != shop
        or existing.topic != topic
        or not same_payload
        or (existing.event_id and event_id and existing.event_id != event_id)
    ):
        audit(
            db, "delivery", existing.id, "delivery_id_conflict", correlation_id=existing.webhook_id
        )
        db.commit()
        raise HTTPException(409, "Delivery ID already associated with different order input")
    audit(
        db,
        "delivery",
        existing.id,
        "duplicate_delivery_ignored",
        correlation_id=existing.webhook_id,
    )
    db.commit()
    return JSONResponse(
        {"received": True, "duplicate": True, "delivery_id": existing.id},
        status_code=200,
    )


def validate_event_replay(db, shop, topic, event_id, payload):
    """Bind a nonempty event identity to its first accepted minimized body.

    Different delivery IDs still retain independent delivery receipts. The
    event scope includes the shop and topic; headers alone are not signed.
    """
    if not event_id:
        return
    if db.get_bind().dialect.name == "postgresql":
        identity = json.dumps(["shopify-event", shop, topic, event_id]).encode()
        lock_key = int.from_bytes(hashlib.sha256(identity).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    first = db.scalar(
        select(Delivery)
        .where(
            Delivery.shop_domain == shop,
            Delivery.topic == topic,
            Delivery.event_id == event_id,
        )
        .order_by(Delivery.id)
        .limit(1)
    )
    if first is None:
        return
    try:
        matches = minimized_order_payload(first.payload) == payload
    except (ValueError, TypeError, UnicodeError):
        matches = False
    if not matches:
        audit(db, "delivery", first.id, "event_id_conflict", correlation_id=first.webhook_id)
        db.commit()
        raise HTTPException(409, "Event ID already associated with different order input")


@router.post("/webhooks/shopify/orders")
def shopify_order(
    request: Request,
    background: BackgroundTasks,
    raw: bytes = Depends(webhook_body),
    db: Session = Depends(get_db),
):
    # Database operations run in the sync worker pool, not on the ASGI event loop.
    mark(request, "handler_started")
    reject_ambiguous_shopify_headers(request)
    if not verify_shopify(raw, request.headers.get("x-shopify-hmac-sha256")):
        raise HTTPException(401, "invalid webhook signature")
    try:
        payload = json.loads(
            raw, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant
        )
    except (ValueError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Order payload must be an object")
    try:
        payload = minimized_order_payload(payload)
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid order fields") from None
    webhook_id = request.headers.get("x-shopify-webhook-id", "")
    topic = request.headers.get("x-shopify-topic", "orders/create")
    shop = request.headers.get("x-shopify-shop-domain")
    if not request.headers.get("x-shopify-webhook-id"):
        raise HTTPException(400, "missing Shopify delivery ID")
    try:
        shop = canonical_shop_domain(shop or "")
    except ValueError:
        raise HTTPException(400, "missing or invalid Shopify shop domain") from None
    if settings.shopify_store_domain and shop.lower() != settings.shopify_store_domain.lower():
        raise HTTPException(403, "unexpected Shopify shop")
    if topic not in ("orders/create", "orders/updated"):
        raise HTTPException(422, "unsupported Shopify topic")
    event_id = request.headers.get("x-shopify-event-id")
    if (
        not valid_text_fields(webhook_id, shop, event_id)
        or len(webhook_id) > 150
        or len(shop) > 255
        or (event_id and len(event_id) > 150)
    ):
        raise HTTPException(422, "Invalid header length")
    shop = shop.lower()
    mark(request, "validated")
    bound_transaction_lock_wait(db)
    mark(request, "lock_policy_ready")
    existing = db.scalar(
        select(Delivery)
        .where(Delivery.webhook_id == webhook_id)
        .execution_options(populate_existing=True)
    )
    mark(request, "delivery_checked")
    if existing:
        return acknowledge_existing_delivery(
            db, existing, shop=shop, topic=topic, event_id=event_id, payload=payload
        )
    validate_event_replay(db, shop, topic, event_id, payload)
    mark(request, "database_checked")
    delivery = Delivery(
        webhook_id=webhook_id,
        event_id=event_id,
        topic=topic,
        shop_domain=shop,
        payload=payload,
        status="received",
    )
    try:
        db.add(delivery)
        db.flush()
        delivery_id = delivery.id
        mark(request, "flushed")
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_received",
            details={"topic": topic},
            correlation_id=webhook_id,
        )
        mark(request, "audit_staged")
        db.flush()
        mark(request, "audit_flushed")
        db.commit()
        mark(request, "committed")
    except IntegrityError:
        db.rollback()
        bound_transaction_lock_wait(db)
        existing = db.scalar(
            select(Delivery)
            .where(Delivery.webhook_id == webhook_id)
            .execution_options(populate_existing=True)
        )
        if existing:
            return acknowledge_existing_delivery(
                db, existing, shop=shop, topic=topic, event_id=event_id, payload=payload
            )
        raise
    # The acknowledged ID was captured in the transaction; do not introduce a
    # new database dependency after committing the durable delivery.
    notify(background, "orders")
    return JSONResponse({"received": True, "delivery_id": delivery_id}, status_code=202)


@router.post("/api/n8n/process-delivery/{delivery_id}")
def n8n_process(
    delivery_id: int,
    x_n8n_secret: Annotated[list[str] | None, Header()] = None,
    db: Session = Depends(get_db),
):
    if not valid_worker_header(x_n8n_secret):
        raise HTTPException(401)
    return process_delivery(db, delivery_id)


@router.post("/api/n8n/process-next")
def n8n_next(
    x_n8n_secret: Annotated[list[str] | None, Header()] = None,
    db: Session = Depends(get_db),
    batch_size: int = Query(1, ge=1, le=5),
):
    if not valid_worker_header(x_n8n_secret):
        raise HTTPException(401)
    return run_batch(db, 1, process_next_delivery, batch_size, "processed")


class Inquiry(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    order_ref: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=320)
    request_key: str | None = Field(default=None, max_length=150)


@router.post("/api/support", status_code=202)
def support_api(
    data: Inquiry,
    background: BackgroundTasks,
    x_n8n_secret: Annotated[list[str] | None, Header()] = None,
    db: Session = Depends(get_db),
):
    if not valid_worker_header(x_n8n_secret):
        raise HTTPException(401)
    if not data.message.strip() or not valid_text_fields(
        data.message, data.order_ref, data.email, data.request_key
    ):
        raise HTTPException(422, "Invalid inquiry fields")
    try:
        case = queue_support(
            db, data.message, data.order_ref, data.email, data.request_key, actor="integration"
        )
    except SupportRequestKeyConflict:
        raise HTTPException(
            409, "request_key is already associated with different inquiry details"
        ) from None
    notify(background, "support")
    return {"case_id": case.id, "status": case.status}


@router.post("/api/n8n/triage-next")
def triage_next(
    x_n8n_secret: Annotated[list[str] | None, Header()] = None,
    db: Session = Depends(get_db),
    batch_size: int = Query(1, ge=1, le=5),
    mock_only: bool = Query(False),
):
    if not valid_worker_header(x_n8n_secret):
        raise HTTPException(401)
    # The extra scheduled poll must never increase external AI invocation cadence.
    if mock_only and settings.llm_mode != "mock":
        return {"status": "disabled", "reason": "mock_only"}
    # External AI can take substantially longer than mock triage. Retain the
    # existing single-item behavior there until a separate capacity test.
    return run_batch(
        db,
        2,
        process_next_support,
        batch_size if settings.llm_mode == "mock" else 1,
        "needs_review",
    )


@router.post("/api/n8n/delayed-exceptions")
def scan_delayed(
    x_n8n_secret: Annotated[list[str] | None, Header()] = None,
    db: Session = Depends(get_db),
):
    if not valid_worker_header(x_n8n_secret):
        raise HTTPException(401)
    with worker_poll(db, 3):
        return _scan_delayed(db)


def _scan_delayed(db):
    scanned, new_exceptions, delayed_scan_has_more = scan_delayed_orders(db)
    bound_worker_lock_wait(db)
    # Select candidates without row locks: execute_approved acquires the shared
    # subject advisory lock before locking any revision, keeping the lock order
    # consistent with decision, refresh, and manual retry requests.
    pending = db.scalars(
        select(Approval)
        .where(
            Approval.status == "approved",
            Approval.execution_status.in_(["queued", "retryable"]),
            or_(Approval.next_attempt_at.is_(None), Approval.next_attempt_at <= utcnow()),
        )
        .order_by(Approval.id)
        .limit(20)
    ).all()
    action_outcomes = {
        "succeeded": 0,
        "blocked_prior_outcome": 0,
        "superseded": 0,
        "retryable": 0,
        "exhausted": 0,
        "ambiguous": 0,
        "evidence_changed": 0,
        "invalid_action": 0,
    }
    for approval in pending:
        # A later lock timeout or outage cannot roll back an earlier outcome.
        execute_approved(db, approval, durable=True)
        state = approval.execution_status
        db.commit()
        if state in action_outcomes:
            action_outcomes[state] += 1
    return heartbeat(
        db,
        3,
        {
            "open_delayed_orders": scanned,
            "new_exceptions": new_exceptions,
            "delayed_scan_has_more": delayed_scan_has_more,
            "actions_processed": len(pending),
            "action_outcomes": action_outcomes,
        },
        completed=bool(new_exceptions or action_outcomes["succeeded"]),
        failed=any(
            action_outcomes[state]
            for state in (
                "retryable",
                "exhausted",
                "ambiguous",
                "evidence_changed",
                "invalid_action",
                "blocked_prior_outcome",
                "superseded",
            )
        ),
    )
