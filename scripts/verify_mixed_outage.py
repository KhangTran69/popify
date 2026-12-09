"""Exercise a mixed signed-intake burst through an actual disposable worker outage."""

import argparse
import json
import os
import time
from functools import partial

import httpx
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import Approval, Audit, Case, Delivery, Order
from app.services import as_utc
from scripts.arrival_dispatch import execute_arrivals
from scripts.arrival_plan import checked_timings
from scripts.benchmark import percentile_ms
from scripts.verify_outage import inspect_support
from scripts.verify_scheduled_workload import signed_order, submit_support

ORDER_KEYS = tuple(f"ci-mixed-outage-order-{i}" for i in range(6))
SUPPORT_KEYS = tuple(f"ci-mixed-outage-support-{i}" for i in range(12))


def inspect_orders(db, keys, *, pending):
    waits = []
    for key in keys:
        deliveries = list(db.scalars(select(Delivery).where(Delivery.webhook_id == key)))
        assert len(deliveries) == 1, "Acknowledged delivery lost or duplicated"
        delivery = deliveries[0]
        orders = list(db.scalars(select(Order).where(Order.external_id == key)))
        if pending:
            assert delivery.status == "received" and delivery.attempts == 0 and not orders
            continue
        if delivery.status != "processed":
            continue
        assert delivery.attempts == 1 and delivery.processed_at is not None
        assert len(orders) == 1
        assert not db.scalar(
            select(Approval.id).where(
                Approval.subject_type == "order", Approval.subject_id == orders[0].id
            )
        )
        processed = list(
            db.scalars(
                select(Audit).where(
                    Audit.entity_type == "delivery",
                    Audit.entity_id == delivery.id,
                    Audit.event == "delivery_processed",
                )
            )
        )
        assert len(processed) == 1
        waits.append(
            (as_utc(delivery.processed_at) - as_utc(delivery.received_at)).total_seconds()
        )
    return waits


def enqueue():
    with SessionLocal() as db:
        assert not db.scalar(select(Delivery.id).where(Delivery.webhook_id.in_(ORDER_KEYS)))
        assert not db.scalar(select(Case.id).where(Case.request_key.in_(SUPPORT_KEYS)))
    duplicate_ack = []
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=10) as client:
        tasks = [
            partial(
                signed_order,
                client,
                key,
                duplicate_race=True,
                replay_timings=duplicate_ack,
            )
            for key in ORDER_KEYS
        ]
        tasks.extend(
            partial(submit_support, client, key, paired=False, duplicate_race=True)
            for key in SUPPORT_KEYS
        )
        observations, peak = execute_arrivals(tasks, parallelism=2)
    order_ack = checked_timings([value for _, _, value in observations[: len(ORDER_KEYS)]])
    support_ack = checked_timings([value for _, _, value in observations[len(ORDER_KEYS) :]])
    assert len(duplicate_ack) == len(ORDER_KEYS)
    checked_timings(duplicate_ack)
    assert peak == 2
    assert percentile_ms(order_ack, 0.95) <= 500
    with SessionLocal() as db:
        inspect_orders(db, ORDER_KEYS, pending=True)
        inspect_support(db, SUPPORT_KEYS, pending=True)
    print(
        "MIXED OUTAGE INTAKE "
        + json.dumps(
            {
                "orders": len(order_ack),
                "support_cases": len(support_ack),
                "peak_arrival_tasks": peak,
                "new_order_ack_p95_ms": percentile_ms(order_ack, 0.95),
                "duplicate_order_ack_p95_ms": percentile_ms(duplicate_ack, 0.95),
                "support_pair_ack_p95_ms": percentile_ms(support_ack, 0.95),
                "scope": "synthetic worker outage; database healthy",
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("queue", "pending", "recovered"))
    parser.add_argument("--confirm-disposable", action="store_true", required=True)
    args = parser.parse_args()
    if (
        os.environ.get("POPIFY_ENV") != "development"
        or settings.llm_mode != "mock"
        or settings.allow_external_ai
        or settings.shopify_admin_token
        or settings.openai_api_key
        or settings.shopify_webhook_secret != "synthetic-ci-scheduled-intake-only"
        or not settings.n8n_dispatch_enabled
    ):
        parser.error("Only the disposable synthetic outage stack is supported")
    if args.stage == "queue":
        enqueue()
        return
    if args.stage == "pending":
        with SessionLocal() as db:
            inspect_orders(db, ORDER_KEYS, pending=True)
            inspect_support(db, SUPPORT_KEYS, pending=True)
        print("PASS: mixed signed receipts survived API restart with workers stopped")
        return
    start = time.monotonic()
    while time.monotonic() - start < 150:
        with SessionLocal() as db:
            orders = inspect_orders(db, ORDER_KEYS, pending=False)
            support = inspect_support(db, SUPPORT_KEYS, pending=False)
            if len(orders) == len(ORDER_KEYS) and len(support) == len(SUPPORT_KEYS):
                print(
                    "MIXED OUTAGE RECOVERY "
                    + json.dumps(
                        {
                            "orders": len(orders),
                            "support_cases": len(support),
                            "order_receipt_to_processing_p95_seconds": percentile_ms(
                                checked_timings(orders), 0.95
                            ),
                            "support_receipt_to_draft_p95_seconds": percentile_ms(
                                checked_timings(support), 0.95
                            ),
                            "remaining_fixture_backlog": 0,
                            "observed_recovery_wait_seconds": round(time.monotonic() - start, 3),
                            "scope": "synthetic, outage-inclusive elapsed time, not normal queue SLA",
                        }
                    )
                )
                return
        time.sleep(2)
    raise RuntimeError("Mixed outage fixture did not drain through scheduled workers")


if __name__ == "__main__":
    main()
