"""Integration endpoints: Shopify webhooks and n8n worker APIs."""

import json
import secrets
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.deps import heartbeat, operator, verify_csrf
from app.integrations import verify_shopify
from app.models import Approval, Audit, Case, Delivery, Order, utcnow
from app.services import (
    SupportRequestKeyConflict,
    audit,
    execute_approved,
    process_delivery,
    process_support,
    queue_support,
)

router = APIRouter()


@router.post("/webhooks/shopify/orders")
async def shopify_order(request: Request, db: Annotated[Session, Depends(get_db)]):
    max_body_bytes = 1_000_000
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_body_bytes:
                raise HTTPException(413, "Webhook exceeds 1 MB")
        except ValueError:
            raise HTTPException(400, "invalid Content-Length") from None

    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > max_body_bytes:
            raise HTTPException(413, "Webhook exceeds 1 MB")
        raw.extend(chunk)
    raw_bytes = bytes(raw)
    if not verify_shopify(raw_bytes, request.headers.get("x-shopify-hmac-sha256")):
        raise HTTPException(401, "invalid webhook signature")
    try:
        payload = json.loads(raw_bytes)
    except ValueError:
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Order payload must be an object")
    webhook_id = request.headers.get("x-shopify-webhook-id", "")
    topic = request.headers.get("x-shopify-topic", "orders/create")
    shop = request.headers.get("x-shopify-shop-domain")
    if not request.headers.get("x-shopify-webhook-id"):
        raise HTTPException(400, "missing Shopify delivery ID")
    if not shop or not shop.lower().endswith(".myshopify.com"):
        raise HTTPException(400, "missing or invalid Shopify shop domain")
    if settings.shopify_store_domain and shop.lower() != settings.shopify_store_domain.lower():
        raise HTTPException(403, "unexpected Shopify shop")
    if topic not in ("orders/create", "orders/updated"):
        raise HTTPException(422, "unsupported Shopify topic")
    if len(webhook_id) > 150 or len(shop) > 255:
        raise HTTPException(422, "Invalid header length")
    shop = shop.lower()
    existing = db.scalar(select(Delivery).where(Delivery.webhook_id == webhook_id))
    if existing:
        db.add(
            Audit(
                correlation_id=webhook_id,
                entity_type="delivery",
                entity_id=existing.id,
                event="duplicate_delivery_ignored",
                details={"webhook_id": webhook_id},
            )
        )
        db.commit()
        return JSONResponse({"received": True, "duplicate": True}, status_code=200)
    delivery = Delivery(
        webhook_id=webhook_id,
        event_id=request.headers.get("x-shopify-event-id"),
        topic=topic,
        shop_domain=shop,
        payload=payload,
        status="received",
    )
    try:
        db.add(delivery)
        db.flush()
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_received",
            details={"topic": topic},
            correlation_id=webhook_id,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(Delivery).where(Delivery.webhook_id == webhook_id))
        if existing:
            audit(
                db,
                "delivery",
                existing.id,
                "duplicate_delivery_ignored",
                correlation_id=webhook_id,
            )
            db.commit()
            return JSONResponse({"received": True, "duplicate": True}, status_code=200)
        raise
    db.refresh(delivery)
    return JSONResponse({"received": True, "delivery_id": delivery.id}, status_code=202)


@router.post("/api/n8n/process-delivery/{delivery_id}")
def n8n_process(
    delivery_id: int,
    x_n8n_secret: Annotated[str | None, Header()] = None,
    *,
    db: Annotated[Session, Depends(get_db)],
):
    if not secrets.compare_digest(x_n8n_secret or "", settings.n8n_webhook_secret):
        raise HTTPException(401)
    return process_delivery(db, delivery_id)


@router.post("/api/n8n/process-next")
def n8n_next(
    x_n8n_secret: Annotated[str | None, Header()] = None, *, db: Annotated[Session, Depends(get_db)]
):
    if not secrets.compare_digest(x_n8n_secret or "", settings.n8n_webhook_secret):
        raise HTTPException(401)
    pending = db.scalar(
        select(Delivery)
        .where(
            or_(Delivery.next_attempt_at.is_(None), Delivery.next_attempt_at <= utcnow()),
            (Delivery.status == "received")
            | (
                (Delivery.status == "failed") & (Delivery.attempts < settings.max_delivery_attempts)
            ),
        )
        .order_by(Delivery.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    result = process_delivery(db, pending.id) if pending else {"status": "idle"}
    return heartbeat(
        db,
        1,
        result,
        completed=result["status"] == "processed",
        failed=result["status"] in ("failed", "exhausted"),
    )


class Inquiry(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    order_ref: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=320)
    request_key: str | None = Field(default=None, max_length=150)


@router.post("/api/support", status_code=202)
def support_api(
    data: Inquiry,
    x_n8n_secret: Annotated[str | None, Header()] = None,
    *,
    db: Annotated[Session, Depends(get_db)],
):
    if not secrets.compare_digest(x_n8n_secret or "", settings.n8n_webhook_secret):
        raise HTTPException(401)
    if not data.message.strip():
        raise HTTPException(422, "Message is required")
    try:
        case = queue_support(db, data.message, data.order_ref, data.email, data.request_key)
    except SupportRequestKeyConflict:
        raise HTTPException(
            409, "request_key is already associated with different inquiry details"
        ) from None
    return {"case_id": case.id, "status": case.status}


@router.post("/api/n8n/triage-next")
def triage_next(
    x_n8n_secret: Annotated[str | None, Header()] = None, *, db: Annotated[Session, Depends(get_db)]
):
    if not secrets.compare_digest(x_n8n_secret or "", settings.n8n_webhook_secret):
        raise HTTPException(401)
    case = db.scalar(
        select(Case)
        .where(
            Case.status.in_(["queued", "failed"]),
            or_(Case.next_attempt_at.is_(None), Case.next_attempt_at <= utcnow()),
        )
        .order_by(Case.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if not case:
        return heartbeat(db, 2, {"status": "idle"})
    case = process_support(db, case)
    return heartbeat(
        db,
        2,
        {"case_id": case.id, "status": case.status},
        completed=case.status == "needs_review",
        failed=case.status in ("failed", "exhausted"),
    )


@router.post("/api/demo/order")
def demo_order(
    request: Request,
    csrf_token: Annotated[str, Form(...)],
    actor: Annotated[str, Depends(operator)],
    db: Annotated[Session, Depends(get_db)],
):
    verify_csrf(request, csrf_token)

    payload = {
        "id": f"DEMO-{uuid.uuid4().hex[:6]}",
        "name": f"#D{uuid.uuid4().hex[:5].upper()}",
        "email": "alex@example.test",
        "currency": "USD",
        "total_price": "84.00",
        "fulfillment_status": None,
        "financial_status": "paid",
        "created_at": utcnow().isoformat(),
        "updated_at": utcnow().isoformat(),
    }
    d = Delivery(
        webhook_id="demo-" + uuid.uuid4().hex,
        topic="orders/create",
        shop_domain="demo.myshopify.com",
        payload=payload,
        status="received",
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return RedirectResponse(f"/deliveries/{d.id}", 303)


@router.post("/api/n8n/delayed-exceptions")
def scan_delayed(
    x_n8n_secret: Annotated[str | None, Header()] = None, *, db: Annotated[Session, Depends(get_db)]
):
    from app.services import create_approval

    if not secrets.compare_digest(x_n8n_secret or "", settings.n8n_webhook_secret):
        raise HTTPException(401)
    cutoff = utcnow() - timedelta(hours=settings.order_delay_hours)
    already_approved = exists(
        select(Approval.id).where(
            Approval.kind == "exception",
            Approval.subject_type == "order",
            Approval.subject_id == Order.id,
            Approval.proposed_action == "review_delayed_order",
        )
    )
    delayed_condition = (
        (Order.fulfillment_status == "unfulfilled")
        & (Order.created_at < cutoff)
        & ~already_approved
    )
    rows = db.scalars(
        select(Order).where(delayed_condition).order_by(Order.created_at, Order.id).limit(100)
    ).all()
    created = []
    before = db.scalar(select(func.count(Approval.id))) or 0
    for o in rows:
        a = create_approval(
            db,
            "exception",
            "order",
            o.id,
            "review_delayed_order",
            {
                "order_number": o.order_number,
                "order_id": o.id,
                "hours_threshold": settings.order_delay_hours,
                "created_at": o.created_at.isoformat(),
                "order_fulfillment_status": o.fulfillment_status,
                "order_financial_status": o.financial_status,
                "order_total": f"{o.currency} {o.total}",
                "order_source_updated_at": o.source_updated_at.isoformat(),
            },
        )
        created.append(a.id)
    db.commit()
    new_exceptions = (db.scalar(select(func.count(Approval.id))) or 0) - before
    delayed_scan_has_more = bool(db.scalar(select(exists().where(delayed_condition))))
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
        "retryable": 0,
        "exhausted": 0,
        "ambiguous": 0,
        "evidence_changed": 0,
        "invalid_action": 0,
    }
    for approval in pending:
        execute_approved(db, approval)
        if approval.execution_status in action_outcomes:
            action_outcomes[approval.execution_status] += 1
    db.commit()
    return heartbeat(
        db,
        3,
        {
            "open_delayed_orders": len(created),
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
            )
        ),
    )
