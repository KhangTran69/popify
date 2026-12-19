import hashlib
import json
import logging
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import Session

from app.config import settings
from app.db import bound_worker_lock_wait
from app.metrics import record_queue_wait
from app.models import Delivery, Order, utcnow
from app.privacy import minimized_order_payload
from app.services.common import as_utc, audit, parse_dt
from app.services.execution import retry_delay

log = logging.getLogger("commerceops")


def normalize_order(payload, shop="demo.myshopify.com"):
    oid = payload.get("id") or payload.get("order_id")
    if oid is None:
        raise ValueError("order payload is missing id")
    source_time = payload.get("updated_at") or payload.get("created_at")
    if not source_time:
        raise ValueError("order payload is missing source timestamp")
    fulfillment = payload.get("fulfillment_status") or "unfulfilled"
    return {
        "shop_domain": shop,
        "external_id": str(oid),
        "order_number": str(payload.get("name") or payload.get("order_number") or oid),
        "email": payload.get("email"),
        "currency": payload.get("currency") or "USD",
        "total": str(payload.get("total_price") or payload.get("total") or "0.00"),
        "fulfillment_status": str(fulfillment).lower(),
        "financial_status": str(payload.get("financial_status") or "unknown").lower(),
        "created_at": parse_dt(payload.get("created_at")),
        "source_updated_at": parse_dt(payload.get("updated_at") or payload.get("created_at")),
        "payload": minimized_order_payload(payload),
    }


# Compare only business facts explicitly supplied by the tied receipt. A
# partial update omitting a field is not evidence of a conflicting value.
SOURCE_FACT_FIELDS = {
    "order_number": ("name", "order_number"),
    "email": ("email",),
    "currency": ("currency",),
    "total": ("total_price", "total"),
    "fulfillment_status": ("fulfillment_status",),
    "financial_status": ("financial_status",),
    "created_at": ("created_at",),
}


def equal_timestamp_differences(order, data, payload):
    differences = []
    for field, keys in SOURCE_FACT_FIELDS.items():
        if not any(key in payload for key in keys):
            continue
        saved = getattr(order, field)
        incoming = data[field]
        if field == "created_at":
            if not payload.get("created_at"):
                continue
            saved = as_utc(saved)
        if saved != incoming:
            differences.append(field)
    return differences


def process_delivery(db: Session, delivery_id: int):
    bound_worker_lock_wait(db)
    # A row lock does not refresh SQLAlchemy's existing identity-map object.
    delivery = db.scalar(
        select(Delivery)
        .where(Delivery.id == delivery_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not delivery or delivery.status == "processed":
        return {"status": "duplicate"}
    if settings.shopify_store_domain and delivery.shop_domain != settings.shopify_store_domain:
        # Keep the original receipt, state and attempts intact for authorized review.
        return {"status": "scope_blocked"}
    if delivery.status == "exhausted":
        return {"status": "exhausted"}
    if delivery.next_attempt_at and as_utc(delivery.next_attempt_at) > utcnow():
        return {"status": "deferred"}
    if delivery.status == "failed" and delivery.attempts >= settings.max_delivery_attempts:
        delivery.status = "exhausted"
        delivery.next_attempt_at = None
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_retry_budget_exhausted",
            details={"attempt": delivery.attempts},
            correlation_id=delivery.webhook_id,
        )
        db.commit()
        return {"status": "exhausted"}
    attempts_before = delivery.attempts
    first_wait = (
        (utcnow() - as_utc(delivery.received_at)).total_seconds()
        if attempts_before == 0 and delivery.received_at is not None
        else None
    )
    delivery.attempts += 1
    try:
        data = normalize_order(delivery.payload, delivery.shop_domain)
        # Serialize even the first insert for an order, across different deliveries.
        if db.get_bind().dialect.name == "postgresql":
            lock_key = int.from_bytes(
                hashlib.sha256(f"{data['shop_domain']}:{data['external_id']}".encode()).digest()[
                    :8
                ],
                "big",
                signed=True,
            )
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
        order = db.scalar(
            select(Order)
            .where(
                Order.shop_domain == data["shop_domain"],
                Order.external_id == data["external_id"],
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if order:
            if data["source_updated_at"] > as_utc(order.source_updated_at):
                # Only explicitly supplied source facts are authoritative.
                # Normalization defaults are for first insertion, not evidence
                # that a later partial receipt cleared the saved facts.
                for field, keys in SOURCE_FACT_FIELDS.items():
                    if not any(key in delivery.payload for key in keys):
                        continue
                    if field == "created_at" and not delivery.payload.get("created_at"):
                        continue
                    setattr(order, field, data[field])
                order.source_updated_at = data["source_updated_at"]
                # Keep the exact latest minimized receipt, not a synthesized
                # payload that could be mistaken for the signed source body.
                order.payload = data["payload"]
                audit(
                    db,
                    "order",
                    order.id,
                    "order_updated",
                    details={"webhook_id": delivery.webhook_id},
                    correlation_id=delivery.webhook_id,
                )
            else:
                audit(
                    db,
                    "order",
                    order.id,
                    "stale_event_ignored",
                    details={"webhook_id": delivery.webhook_id},
                    correlation_id=delivery.webhook_id,
                )
                if data["source_updated_at"] == as_utc(order.source_updated_at):
                    differences = equal_timestamp_differences(order, data, delivery.payload)
                    if differences:
                        # Preserve the existing ordering and processing semantics.
                        # Record field names, never the disputed customer values.
                        for entity_type, entity_id in (
                            ("order", order.id),
                            ("delivery", delivery.id),
                        ):
                            audit(
                                db,
                                entity_type,
                                entity_id,
                                "source_timestamp_conflict",
                                details={"differing_fields": differences},
                                correlation_id=delivery.webhook_id,
                            )
        else:
            order = Order(**data)
            db.add(order)
            db.flush()
            audit(
                db,
                "order",
                order.id,
                "order_created",
                details={"webhook_id": delivery.webhook_id},
                correlation_id=delivery.webhook_id,
            )
        delivery.status = "processed"
        delivery.processed_at = utcnow()
        delivery.error = None
        delivery.next_attempt_at = None
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_processed",
            details={"order_id": order.id, "attempt": delivery.attempts},
            correlation_id=delivery.webhook_id,
        )
        db.commit()
        result = {"status": "processed", "order_id": order.id}
    except (OperationalError, DatabaseTimeout):
        # Infrastructure failures (including lock timeout) are retried by the
        # scheduler; they are not evidence of a malformed business record.
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 - persist bounded delivery failure after rollback
        db.rollback()
        bound_worker_lock_wait(db)
        delivery = db.scalar(
            select(Delivery)
            .where(Delivery.id == delivery_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not delivery or delivery.status == "processed":
            return {"status": "duplicate"}
        if settings.shopify_store_domain and delivery.shop_domain != settings.shopify_store_domain:
            return {"status": "scope_blocked"}
        # Rollback releases the row lock. A competing worker can finish or
        # schedule a retry before we reacquire it; never consume its attempt.
        if delivery.status == "exhausted":
            return {"status": "exhausted"}
        if delivery.attempts != attempts_before or (
            delivery.next_attempt_at and as_utc(delivery.next_attempt_at) > utcnow()
        ):
            return {"status": "deferred"}
        delivery.attempts += 1
        delivery.status = (
            "exhausted" if delivery.attempts >= settings.max_delivery_attempts else "failed"
        )
        delivery.next_attempt_at = (
            utcnow() + timedelta(seconds=retry_delay(delivery.attempts))
            if delivery.status == "failed"
            else None
        )
        delivery.error = type(exc).__name__
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_processing_failed",
            details={"error_type": type(exc).__name__, "attempt": delivery.attempts},
            correlation_id=delivery.webhook_id,
        )
        db.commit()
        if first_wait is not None:
            record_queue_wait("orders", first_wait)
        log.error(
            json.dumps(
                {
                    "event": "delivery_processing_failed",
                    "error_type": type(exc).__name__,
                }
            )
        )
        return {"status": "failed"}
    if first_wait is not None:
        record_queue_wait("orders", first_wait)
    return result
