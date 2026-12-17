"""Exercise production configuration and managed identity on disposable PostgreSQL.

The HTTPS TestClient models secure cookies, not a real TLS network connection.
Run only on an explicitly disposable database; each run owns a unique schema.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app import identity, main
from app.config import settings
from app.db import engine, get_db
from app.identity import manage_account, managed_login, revoke_session, session_account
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
from app.operations import operational_snapshot
from app.reconciliation_guard import valid_confirmation
from app.recovery import recovery_page
from app.schema import migration_paths
from app.security import MAX_CONCURRENT_MUTATIONS, RESERVED_WORKER_MUTATIONS
from app.services import (
    lock_approval_lifecycle,
    prior_terminal_execution,
    process_support,
    queue_support,
)
from scripts.migrate import migrate
from scripts.pilot_evidence import summarize_synthetic_orders, summarize_synthetic_support
from scripts.verify_runtime_role import run as verify_runtime_role

PASSWORD = "synthetic-production-test-password"


def token(client):
    return re.search(r'name="csrf_token" value="([^"]+)', client.get("/login").text).group(1)


def sign_in(client, username):
    response = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.status_code
    assert "secure" in response.headers["set-cookie"].lower()
    assert "httponly" in response.headers["set-cookie"].lower()
    return token(client)


def verify_delivery_batches(sessions):
    """Competing HTTP batch calls must preserve per-delivery transaction boundaries."""
    now = utcnow()
    keys = [f"production-batch-{i}" for i in range(9)]
    with sessions() as db:
        for key in keys:
            db.add(
                Delivery(
                    webhook_id=key,
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    payload={
                        "id": key,
                        "created_at": now.isoformat(),
                        "updated_at": now.isoformat(),
                    },
                    status="received",
                )
            )
        db.add(
            Delivery(
                webhook_id="production-batch-future",
                topic="orders/create",
                shop_domain="demo.myshopify.com",
                payload={},
                status="failed",
                attempts=1,
                next_attempt_at=now + timedelta(hours=1),
            )
        )
        db.commit()

    def poll():
        client = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
        try:
            response = client.post(
                "/api/n8n/process-next?batch_size=5",
                headers={"X-N8N-Secret": settings.n8n_webhook_secret},
            )
            assert response.status_code == 200
            return response.json()["outcomes"]["processed"]
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        counts = list(pool.map(lambda _: poll(), range(2)))
    assert sum(counts) == len(keys), counts
    with sessions() as db:
        assert len(list(db.scalars(select(Order).where(Order.external_id.in_(keys))))) == len(keys)
        deliveries = list(db.scalars(select(Delivery).where(Delivery.webhook_id.in_(keys))))
        assert all(d.status == "processed" and d.attempts == 1 for d in deliveries)
        future = db.scalar(select(Delivery).where(Delivery.webhook_id == "production-batch-future"))
        assert future.status == "failed" and future.attempts == 1
    print(
        "PASS: competing bounded batch requests persisted nine orders exactly once at five-item limit and skipped scheduled retry"
    )


def verify_support_batches(sessions):
    keys = [f"production-support-batch-{i}" for i in range(9)]
    with sessions() as db:
        # Exercise the real intake transaction and its selected-store binding.
        for key in keys:
            queue_support(db, "Synthetic inquiry", None, None, key)
        future = queue_support(db, "Synthetic retry", None, None, "production-support-future")
        future.status = "failed"
        future.attempts = 1
        future.next_attempt_at = utcnow() + timedelta(hours=1)
        db.add(
            Case(
                request_key="production-support-unbound",
                message="Synthetic legacy unbound inquiry",
                status="queued",
            )
        )
        db.commit()

    def poll():
        client = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
        try:
            response = client.post(
                "/api/n8n/triage-next?batch_size=5",
                headers={"X-N8N-Secret": settings.n8n_webhook_secret},
            )
            assert response.status_code == 200
            return response.json()["outcomes"]["needs_review"]
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: poll(), range(2))) == len(keys)
    with sessions() as db:
        cases = list(db.scalars(select(Case).where(Case.request_key.in_(keys))))
        assert len(cases) == len(keys) and all(
            c.status == "needs_review" and c.attempts == 1 for c in cases
        )
        for case in cases:
            approvals = list(
                db.scalars(
                    select(Approval).where(
                        Approval.subject_type == "case", Approval.subject_id == case.id
                    )
                )
            )
            assert len(approvals) == 1 and approvals[0].status == "pending"
        future = db.scalar(select(Case).where(Case.request_key == "production-support-future"))
        assert future.status == "failed" and future.attempts == 1
        unbound = db.scalar(select(Case).where(Case.request_key == "production-support-unbound"))
        assert unbound.status == "queued" and unbound.attempts == 0 and unbound.draft is None
        assert not list(
            db.scalars(
                select(Approval).where(
                    Approval.subject_type == "case", Approval.subject_id == unbound.id
                )
            )
        )
    print("PASS: explicit-store triage excluded an unbound historical fixture without mutation")
    print(
        "PASS: competing support batches created nine pending approvals exactly once at five-item limit and skipped future retry"
    )


def verify_worker_lock_contention(sessions):
    """A lock timeout must preserve previously committed work and retry budgets."""
    now = utcnow()
    first_key, blocked_key = "ci-lock-first", "ci-lock-blocked"
    with sessions() as db:
        for key, external in ((first_key, first_key), (blocked_key, "production-batch-0")):
            db.add(
                Delivery(
                    webhook_id=key,
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    payload={
                        "id": external,
                        "created_at": now.isoformat(),
                        "updated_at": now.isoformat(),
                    },
                    status="received",
                )
            )
        db.commit()
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        with sessions() as blocker:
            blocker.scalar(
                select(Order).where(Order.external_id == "production-batch-0").with_for_update()
            )
            response = client.post("/api/n8n/process-next?batch_size=5", headers=headers)
            assert response.status_code == 503 and response.headers["Retry-After"] == "5"
            with sessions() as db:
                first = db.scalar(select(Delivery).where(Delivery.webhook_id == first_key))
                blocked = db.scalar(select(Delivery).where(Delivery.webhook_id == blocked_key))
                assert first.status == "processed" and first.attempts == 1
                assert blocked.status == "received" and blocked.attempts == 0
                last = db.scalar(
                    select(Audit)
                    .where(Audit.entity_type == "workflow", Audit.entity_id == 1)
                    .order_by(Audit.id.desc())
                    .limit(1)
                )
                assert last.event == "work_failed" and last.details == {
                    "status": "unavailable",
                    "reason": "database_lock_timeout",
                }
            blocker.rollback()
        assert (
            client.post("/api/n8n/process-next?batch_size=5", headers=headers).json()["outcomes"][
                "processed"
            ]
            == 1
        )
        with sessions() as db:
            blocked = db.scalar(select(Delivery).where(Delivery.webhook_id == blocked_key))
            assert blocked.status == "processed" and blocked.attempts == 1
            queue_support(db, "Synthetic inquiry", None, None, "ci-lock-support")
        with sessions() as blocker:
            blocker.execute(text("LOCK TABLE approvals IN SHARE MODE"))
            response = client.post("/api/n8n/triage-next?batch_size=5", headers=headers)
            assert response.status_code == 503
            with sessions() as db:
                case = db.scalar(select(Case).where(Case.request_key == "ci-lock-support"))
                assert case.status == "queued" and case.attempts == 0
                assert not list(
                    db.scalars(
                        select(Approval).where(
                            Approval.subject_type == "case", Approval.subject_id == case.id
                        )
                    )
                )
                last = db.scalar(
                    select(Audit)
                    .where(Audit.entity_type == "workflow", Audit.entity_id == 2)
                    .order_by(Audit.id.desc())
                    .limit(1)
                )
                assert (
                    last.event == "work_failed"
                    and last.details["reason"] == "database_lock_timeout"
                )
            blocker.rollback()
        assert (
            client.post("/api/n8n/triage-next?batch_size=5", headers=headers).json()["outcomes"][
                "needs_review"
            ]
            == 1
        )
        with sessions() as db:
            case = db.scalar(select(Case).where(Case.request_key == "ci-lock-support"))
            assert case.status == "needs_review" and case.attempts == 1
            approvals = list(
                db.scalars(
                    select(Approval).where(
                        Approval.subject_type == "case", Approval.subject_id == case.id
                    )
                )
            )
            assert len(approvals) == 1 and approvals[0].status == "pending"
    print(
        "PASS: PostgreSQL worker lock timeout returns retryable 503, preserves committed batch items and retry budgets, then drains exactly once"
    )


def verify_delayed_scan_contention(sessions):
    keys = [f"ci-delayed-scan-{i}" for i in range(8)]
    locked_key = keys[-1]
    with sessions() as db:
        for key in keys:
            db.add(
                Order(
                    external_id=key,
                    order_number=key,
                    created_at=utcnow() - timedelta(hours=settings.order_delay_hours + 1),
                )
            )
        db.commit()

    def scan():
        with sessions() as db:
            from app.workers import scan_delayed_orders

            return scan_delayed_orders(db)

    with sessions() as blocker:
        locked = blocker.scalar(
            select(Order).where(Order.external_id == locked_key).with_for_update()
        )
        locked.fulfillment_status = "fulfilled"
        blocker.flush()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: scan(), range(2)))
        assert sum(result[1] for result in results) == len(keys) - 1, results
        blocker.commit()
    assert scan()[1] == 0
    with sessions() as db:
        orders = list(db.scalars(select(Order).where(Order.external_id.in_(keys))))
        for order in orders:
            approvals = list(
                db.scalars(
                    select(Approval).where(
                        Approval.subject_type == "order",
                        Approval.subject_id == order.id,
                        Approval.proposed_action == "review_delayed_order",
                    )
                )
            )
            assert len(approvals) == (0 if order.external_id == locked_key else 1)
            assert all(a.status == "pending" for a in approvals)
    print(
        "PASS: competing delayed scans report only their own inserts and skip an order being fulfilled"
    )


def verify_signed_event_contention(sessions):
    """Two different signed bodies racing for one scoped event cannot both enter."""
    identity = "ci-event-contention"
    shop = settings.shopify_store_domain or "demo.myshopify.com"
    timestamp = utcnow().isoformat()

    def send(index):
        raw = json.dumps({"id": f"{identity}-{index}", "updated_at": timestamp}).encode()
        signature = base64.b64encode(
            hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
        ).decode()
        with TestClient(main.app, base_url="https://testserver") as client:
            return client.post(
                "/webhooks/shopify/orders",
                content=raw,
                headers={
                    "X-Shopify-Hmac-SHA256": signature,
                    "X-Shopify-Webhook-Id": f"{identity}-{index}",
                    "X-Shopify-Event-Id": identity,
                    "X-Shopify-Shop-Domain": shop,
                    "X-Shopify-Topic": "orders/create",
                },
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, range(2)))
    assert sorted(results) == [202, 409], results
    with sessions() as db:
        rows = list(db.scalars(select(Delivery).where(Delivery.event_id == identity)))
        assert len(rows) == 1 and rows[0].status == "received"
        conflicts = list(
            db.scalars(
                select(Audit).where(
                    Audit.entity_type == "delivery",
                    Audit.entity_id == rows[0].id,
                    Audit.event == "event_id_conflict",
                )
            )
        )
        assert len(conflicts) == 1
        delivery_id = rows[0].id
    with TestClient(main.app, base_url="https://testserver") as client:
        response = client.post(
            f"/api/n8n/process-delivery/{delivery_id}",
            headers={"X-N8N-Secret": settings.n8n_webhook_secret},
        )
        assert response.json()["status"] == "processed"
    print("PASS: competing signed event bodies preserve one accepted delivery and conflict audit")


def verify_admission_recovery(sessions):
    """Exercise real ASGI routing and PostgreSQL work while intake holds its budget."""
    keys = [f"ci-admission-{i}" for i in range(3)]
    workers = {"X-N8N-Secret": settings.n8n_webhook_secret}

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            for key in keys:
                now = utcnow()
                raw = json.dumps(
                    {
                        "id": key,
                        "name": key,
                        "created_at": (
                            now - timedelta(hours=settings.order_delay_hours + 1)
                        ).isoformat(),
                        "updated_at": now.isoformat(),
                        "fulfillment_status": "unfulfilled",
                    }
                ).encode()
                signature = base64.b64encode(
                    hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
                ).decode()
                response = await client.post(
                    "/webhooks/shopify/orders",
                    content=raw,
                    headers={
                        "X-Shopify-Hmac-SHA256": signature,
                        "X-Shopify-Webhook-Id": key,
                        "X-Shopify-Shop-Domain": "demo.myshopify.com",
                        "X-Shopify-Topic": "orders/create",
                    },
                )
                assert response.status_code == 202
                response = await client.post(
                    "/api/support",
                    json={"message": "Synthetic admission inquiry", "request_key": key},
                    headers=workers,
                )
                assert response.status_code == 202

            entered = asyncio.Queue()
            release = asyncio.Event()

            async def synthetic_body():
                await entered.put(True)
                await release.wait()
                yield b"{}"

            ordinary = MAX_CONCURRENT_MUTATIONS - RESERVED_WORKER_MUTATIONS
            held = [
                asyncio.create_task(
                    client.post("/webhooks/shopify/orders", content=synthetic_body())
                )
                for _ in range(ordinary)
            ]
            try:
                async with asyncio.timeout(12):
                    for _ in held:
                        await entered.get()
                    metrics = await client.get("/metrics")
                    assert (
                        f'popify_mutation_admission_active{{kind="ordinary"}} {ordinary}'
                        in metrics.text
                    )
                    rejected = await client.post("/webhooks/shopify/orders", content=b"{}")
                    assert rejected.status_code == 503
                    order, support = await asyncio.gather(
                        client.post("/api/n8n/process-next?batch_size=5", headers=workers),
                        client.post("/api/n8n/triage-next?batch_size=5", headers=workers),
                    )
                    assert order.status_code == support.status_code == 200
                    assert order.json()["outcomes"]["processed"] == len(keys)
                    assert support.json()["outcomes"]["needs_review"] == len(keys)
                    scan = await client.post("/api/n8n/delayed-exceptions", headers=workers)
                    assert scan.status_code == 200 and scan.json()["new_exceptions"] >= len(keys)
            finally:
                release.set()
                results = await asyncio.gather(*held, return_exceptions=True)
            assert all(
                isinstance(result, httpx.Response) and result.status_code == 401
                for result in results
            )
            assert (await client.post("/webhooks/shopify/orders", content=b"{}")).status_code == 401
            metrics = await client.get("/metrics")
            for kind in ("ordinary", "orders", "support", "approvals"):
                assert f'popify_mutation_admission_active{{kind="{kind}"}} 0' in metrics.text

    asyncio.run(scenario())
    with sessions() as db:
        deliveries = list(db.scalars(select(Delivery).where(Delivery.webhook_id.in_(keys))))
        cases = list(db.scalars(select(Case).where(Case.request_key.in_(keys))))
        orders = list(db.scalars(select(Order).where(Order.external_id.in_(keys))))
        assert len(deliveries) == len(cases) == len(orders) == len(keys)
        assert all(d.status == "processed" and d.attempts == 1 for d in deliveries)
        assert all(c.status == "needs_review" and c.attempts == 1 for c in cases)
        for subject_type, subjects in (("order", orders), ("case", cases)):
            for subject in subjects:
                approvals = list(
                    db.scalars(
                        select(Approval).where(
                            Approval.subject_type == subject_type,
                            Approval.subject_id == subject.id,
                        )
                    )
                )
                assert len(approvals) == 1 and approvals[0].status == "pending"
                assert not db.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{approvals[0].id}"
                    )
                )
    print("PASS: saturated ASGI intake preserves PostgreSQL worker progress and pending approvals")


def verify_order_pilot(sessions, worker, reviewer, reviewer_token):
    """Signed initial receipts, stale decision, fresh review and completed mock action."""
    key = "ci-order-pilot"
    shop = settings.shopify_store_domain or "demo.myshopify.com"
    created = utcnow() - timedelta(hours=settings.order_delay_hours + 2)
    timestamp = utcnow()
    body = {
        "id": key,
        "name": "#CI-ORDER-PILOT",
        "created_at": created.isoformat(),
        "updated_at": timestamp.isoformat(),
        "fulfillment_status": "unfulfilled",
        "financial_status": "paid",
        "total_price": "12.00",
    }
    worker_headers = {"X-N8N-Secret": settings.n8n_webhook_secret}

    def send(payload, receipt, topic):
        raw = json.dumps(payload).encode()
        signature = base64.b64encode(
            hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
        ).decode()
        return worker.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": signature,
                "X-Shopify-Webhook-Id": receipt,
                "X-Shopify-Event-Id": receipt,
                "X-Shopify-Shop-Domain": shop,
                "X-Shopify-Topic": topic,
            },
        )

    def process(response):
        assert response.status_code == 202
        assert (
            worker.post(
                f"/api/n8n/process-delivery/{response.json()['delivery_id']}",
                headers=worker_headers,
            ).json()["status"]
            == "processed"
        )

    def scan():
        assert worker.post("/api/n8n/delayed-exceptions", headers=worker_headers).status_code == 200

    process(send(body, key, "orders/create"))
    assert send(body, key, "orders/create").status_code == 200
    scan()
    with sessions() as db:
        order = db.scalar(select(Order).where(Order.external_id == key))
        original = db.scalar(
            select(Approval).where(
                Approval.subject_type == "order", Approval.subject_id == order.id
            )
        )
        original_id = original.id
    changed = {
        **body,
        "total_price": "14.00",
        "updated_at": (timestamp + timedelta(seconds=1)).isoformat(),
    }
    process(send(changed, key + "-update", "orders/updated"))
    process(send(body, key + "-late", "orders/updated"))
    form = {"csrf_token": reviewer_token, "decision": "approved"}
    assert reviewer.post(f"/approvals/{original_id}/decision", data=form).status_code == 409
    assert (
        reviewer.post(
            f"/approvals/{original_id}/refresh", data={"csrf_token": reviewer_token}
        ).status_code
        == 303
    )
    with sessions() as db:
        replacement = db.get(Approval, original_id).replacement_approval_id
        assert replacement
        assert db.get(Approval, replacement).status == "pending"
        assert not db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{original_id}"
            )
        )
    assert reviewer.post(f"/approvals/{replacement}/decision", data=form).status_code == 303
    scan()
    scan()
    with sessions() as db:
        order = db.scalar(select(Order).where(Order.external_id == key))
        assert order.total == "14.00" and order.fulfillment_status == "unfulfilled"
        report = summarize_synthetic_orders(db, [key])
        assert report["receipt_outcomes"]["processed"] == 1
        assert report["case_outcomes"]["mock_success"] == 1
        assert report["approval_revisions"] == 2
        assert report["persisted_execution_attempts"] == 1
    print("SYNTHETIC ORDER PILOT EVIDENCE " + json.dumps(report, sort_keys=True))

    cohort_keys = [key, key + "-rejected", key + "-uncertain", key + "-pending"]
    for extra in cohort_keys[1:]:
        process(send({**body, "id": extra, "name": extra}, extra, "orders/create"))
    scan()
    with sessions() as db:
        reviews = dict(
            db.execute(
                select(Order.external_id, Approval.id)
                .join(Approval, Approval.subject_id == Order.id)
                .where(
                    Order.external_id.in_(cohort_keys[1:]),
                    Approval.subject_type == "order",
                )
            ).all()
        )
    assert (
        reviewer.post(
            f"/approvals/{reviews[cohort_keys[1]]}/decision",
            data={**form, "decision": "rejected"},
        ).status_code
        == 303
    )
    assert (
        reviewer.post(f"/approvals/{reviews[cohort_keys[2]]}/decision", data=form).status_code
        == 303
    )
    old_ambiguous = settings.mock_action_ambiguous
    try:
        settings.mock_action_ambiguous = True
        scan()
        scan()
    finally:
        settings.mock_action_ambiguous = old_ambiguous
    with sessions() as db:
        mixed = summarize_synthetic_orders(db, cohort_keys)
        assert mixed["receipt_outcomes"] == {"processed": 4, "incomplete": 0, "inconsistent": 0}
        assert mixed["case_outcomes"] == {
            "mock_success": 1,
            "rejected": 1,
            "uncertain": 1,
            "incomplete": 1,
            "inconsistent": 0,
        }
        assert mixed["approval_revisions"] == 5
        assert mixed["persisted_execution_attempts"] == 2
        assert mixed["durations_seconds"]["intake_to_mock_success"]["samples"] == 1
    print("SYNTHETIC MIXED ORDER EVIDENCE " + json.dumps(mixed, sort_keys=True))


def verify_recovery(sessions, worker, support, support_token, reviewer, reviewer_token):
    """Exercise actual HTTP contracts and PostgreSQL state, all provider outcomes synthetic."""
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}

    def queue_case(key):
        assert (
            support.post(
                "/support",
                data={
                    "csrf_token": support_token,
                    "message": "Synthetic order status inquiry",
                    "request_key": key,
                },
            ).status_code
            == 303
        )
        assert (
            worker.post("/api/n8n/triage-next", headers=headers).json()["status"] == "needs_review"
        )
        with sessions() as db:
            case = db.scalar(select(Case).where(Case.request_key == key))
            return db.scalar(
                select(Approval.id).where(
                    Approval.subject_type == "case",
                    Approval.subject_id == case.id,
                    Approval.proposed_action == "send_reply",
                )
            )

    def decide(approval_id):
        path = f"/approvals/{approval_id}/decision"
        assert (
            reviewer.post(
                path, data={"decision": "approved", "csrf_token": reviewer_token}
            ).status_code
            == 303
        )

    def scan():
        assert worker.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200

    def execution(db, approval_id):
        return db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )

    old_ambiguous, old_failures, old_delay = (
        settings.mock_action_ambiguous,
        settings.mock_action_failures,
        settings.retry_base_seconds,
    )
    try:
        ambiguous = queue_case("production-uncertain")
        decide(ambiguous)
        settings.mock_action_ambiguous = True
        scan()
        scan()
        with sessions() as db:
            assert db.get(Approval, ambiguous).execution_status == "ambiguous"
            assert execution(db, ambiguous).attempts == 1
        retry_path = f"/approvals/{ambiguous}/retry"
        assert reviewer.post(retry_path, data={"csrf_token": reviewer_token}).status_code == 409
        reconcile_path = f"/approvals/{ambiguous}/reconcile"
        data = {
            "outcome": "still_unknown",
            "explanation": "Synthetic evidence remains inconclusive.",
            "reference": "",
            "csrf_token": reviewer_token,
        }
        assert (
            support.post(reconcile_path, data={**data, "csrf_token": support_token}).status_code
            == 403
        )
        assert reviewer.post(reconcile_path, data=data).status_code == 303
        assert reviewer.post(reconcile_path, data=data).status_code == 303
        assert reviewer.post(retry_path, data={"csrf_token": reviewer_token}).status_code == 409
        data.update(
            outcome="confirmed_not_executed",
            explanation="Synthetic fixture confirms no external action occurred.",
            reference="CI-SYNTHETIC-EVIDENCE",
        )
        assert reviewer.post(reconcile_path, data=data).status_code == 303
        assert (
            reviewer.post(
                f"/approvals/{ambiguous}/refresh", data={"csrf_token": reviewer_token}
            ).status_code
            == 303
        )
        with sessions() as db:
            original = db.get(Approval, ambiguous)
            replacement = original.replacement_approval_id
            assert replacement and db.get(Approval, replacement).status == "pending"
            assert (
                execution(db, ambiguous).state == "ambiguous"
                and execution(db, ambiguous).attempts == 1
            )
            rows = list(
                db.scalars(
                    select(ExecutionReconciliation).where(
                        ExecutionReconciliation.approval_id == ambiguous
                    )
                )
            )
            assert len(rows) == 2 and all(row.actor == "ci-reviewer" for row in rows)
        settings.mock_action_ambiguous = False
        scan()
        with sessions() as db:
            assert execution(db, replacement) is None
        decide(replacement)
        scan()
        with sessions() as db:
            assert execution(db, replacement).state == "succeeded"
        transient = queue_case("production-transient")
        decide(transient)
        settings.mock_action_failures = 1
        settings.retry_base_seconds = 2
        scan()
        scan()
        with sessions() as db:
            assert (
                execution(db, transient).state == "retryable"
                and execution(db, transient).attempts == 1
            )
        time.sleep(2.2)
        scan()
        scan()
        with sessions() as db:
            assert (
                execution(db, transient).state == "succeeded"
                and execution(db, transient).attempts == 2
            )
        started = queue_case("production-started")
        decide(started)
        with sessions() as db:
            approval = db.get(Approval, started)
            db.add(
                ActionExecution(
                    idempotency_key=f"approval:{started}",
                    proposed_action=approval.proposed_action,
                    evidence_hash=approval.evidence_hash,
                    state="started",
                    attempts=1,
                )
            )
            db.commit()
        scan()
        scan()
        with sessions() as db:
            assert (
                execution(db, started).state == "ambiguous" and execution(db, started).attempts == 1
            )
            assert db.get(Approval, started).execution_status == "ambiguous"
        rejected = queue_case("production-rejected")
        assert (
            reviewer.post(
                f"/approvals/{rejected}/decision",
                data={"decision": "rejected", "csrf_token": reviewer_token},
            ).status_code
            == 303
        )
        scan()
        with sessions() as db:
            assert execution(db, rejected) is None
            report = summarize_synthetic_support(
                db,
                [
                    "production-identity-test",
                    "production-uncertain",
                    "production-transient",
                    "production-started",
                    "production-rejected",
                ],
            )
        assert report["case_outcomes"] == {
            "mock_success": 3,
            "rejected": 1,
            "uncertain": 1,
            "incomplete": 0,
            "inconsistent": 0,
        }
        assert report["durations_seconds"]["queue_to_draft"]["samples"] == 5
        assert report["durations_seconds"]["request_to_decision"]["samples"] == 6
        assert report["durations_seconds"]["queue_to_mock_success"]["samples"] == 3
        print("SYNTHETIC PILOT EVIDENCE " + json.dumps(report, sort_keys=True))
        # A replacement success cannot hide missing predecessor reconciliation evidence.
        # Corrupt only the disposable transaction, then roll it back.
        with sessions() as db:
            events = list(
                db.scalars(
                    select(Audit).where(
                        Audit.entity_type == "approval",
                        Audit.entity_id == ambiguous,
                        Audit.event == "execution_outcome_reconciled",
                    )
                )
            )
            assert len(events) == 2
            original = db.get(Approval, ambiguous)
            successor = db.get(Approval, replacement)
            assert valid_confirmation(db, original)
            assert prior_terminal_execution(db, successor) is None
            try:
                # This verifier deliberately models owner-level corruption to prove
                # that a missing audit row is detected. The runtime guard remains
                # authoritative; this test-only change is rolled back immediately.
                db.execute(
                    text("ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only")
                )
                db.delete(events[0])
                db.flush()
                assert not valid_confirmation(db, original)
                assert prior_terminal_execution(db, successor).id == execution(db, ambiguous).id
                rows, _, _, _ = recovery_page(db, category="blocked")
                assert any(row["record_id"] == ambiguous and row["inconsistent"] for row in rows)
                snapshot = operational_snapshot(db)
                assert snapshot["queues"]["inconsistent_reconciliations"] == 1
                assert any(
                    alert["code"] == "reconciliation_integrity_failed"
                    for alert in snapshot["alerts"]
                )
                damaged = summarize_synthetic_support(db, ["production-uncertain"])
                assert damaged["case_outcomes"]["inconsistent"] == 1
                assert damaged["case_outcomes"]["mock_success"] == 0
                assert damaged["durations_seconds"]["queue_to_mock_success"]["samples"] == 0
            finally:
                db.rollback()
                db.execute(
                    text("ALTER TABLE audit_events ENABLE ALWAYS TRIGGER audit_events_append_only")
                )
            restored = summarize_synthetic_support(db, ["production-uncertain"])
            assert restored["case_outcomes"]["mock_success"] == 1
            assert valid_confirmation(db, db.get(Approval, ambiguous))
            assert operational_snapshot(db)["queues"]["inconsistent_reconciliations"] == 0
        print("PASS: missing reconciliation audit blocks reuse, alerts and excludes cohort success")
        print(
            "PASS: PostgreSQL HTTP recovery: uncertainty blocked, reconciliation idempotent, fresh approval required, due retry only, persisted started attempt fails closed"
        )
    finally:
        (
            settings.mock_action_ambiguous,
            settings.mock_action_failures,
            settings.retry_base_seconds,
        ) = old_ambiguous, old_failures, old_delay


def verify_mutation_revocation_order(sessions):
    with sessions() as db:
        manage_account(db, "ci-race-reviewer", "create", role="reviewer", password=PASSWORD)
        _, token, wait = managed_login(db, "ci-race-reviewer", PASSWORD, "synthetic-race")
        assert token and not wait
    attempting = Event()
    finished = Event()

    def revoke():
        with sessions() as db:
            attempting.set()
            manage_account(db, "ci-race-reviewer", "role", role="auditor")
        finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with sessions() as db:
            assert session_account(db, token, lock_mutation=True).role == "reviewer"
            future = pool.submit(revoke)
            assert attempting.wait(5)
            assert not finished.wait(0.3), (
                "Revocation did not wait for in-flight authorized transaction"
            )
            db.commit()
        future.result(timeout=10)
    with sessions() as db:
        assert session_account(db, token, lock_mutation=True) is None
    print("PASS: revocation serialized with authorized mutation; stale session denied after commit")


def verify_admin_logout_order(sessions):
    """An administrator's logout must serialize with account administration."""
    with sessions() as db:
        manage_account(db, "ci-race-admin", "create", role="admin", password=PASSWORD)
        manage_account(db, "ci-race-target", "create", role="support", password=PASSWORD)
        _, admin_token, wait = managed_login(db, "ci-race-admin", PASSWORD, "synthetic-admin-race")
        assert admin_token and not wait

    checked, release, logout_attempted = Event(), Event(), Event()
    original_lookup = identity.session_account

    def pause_after_revalidation(db, token, **kwargs):
        account = original_lookup(db, token, **kwargs)
        checked.set()
        if not release.wait(10):
            raise RuntimeError("Administrator race synchronization timed out")
        return account

    def change_role():
        with sessions() as db:
            manage_account(
                db,
                "ci-race-target",
                "role",
                role="reviewer",
                actor="ci-race-admin",
                protect_last_admin=True,
                administrator_token=admin_token,
            )

    def sign_out():
        with sessions() as db:
            account = original_lookup(db, admin_token)
            assert account is not None
            logout_attempted.set()
            revoke_session(db, admin_token, account)

    identity.session_account = pause_after_revalidation
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            change = pool.submit(change_role)
            try:
                assert checked.wait(5)
                logout = pool.submit(sign_out)
                assert logout_attempted.wait(5)
                # The administrator session remains locked through the mutation.
                try:
                    logout.result(timeout=0.5)
                except TimeoutError:
                    pass
                else:
                    raise AssertionError("Logout committed before the authorized account mutation")
            finally:
                release.set()
            change.result(timeout=10)
            logout.result(timeout=10)
    finally:
        identity.session_account = original_lookup

    with sessions() as db:
        assert original_lookup(db, admin_token) is None
        target = db.scalar(
            select(OperatorAccount).where(OperatorAccount.username == "ci-race-target")
        )
        assert target.role == "reviewer"
        try:
            manage_account(
                db,
                "ci-race-target",
                "disable",
                actor="ci-race-admin",
                protect_last_admin=True,
                administrator_token=admin_token,
            )
        except PermissionError:
            db.rollback()
        else:
            raise AssertionError("Logged-out administrator was allowed to mutate an account")
        assert db.scalar(
            select(OperatorAccount.active).where(OperatorAccount.username == "ci-race-target")
        )
    print(
        "PASS: administrator logout serialized with account mutation; logged-out administrator denied"
    )


def verify_account_version_contention(sessions, admin, admin_token):
    """Competing HTTP clients cannot both mutate a reviewed account version."""
    username = "ci-stale-account"
    with sessions() as db:
        manage_account(db, username, "create", role="support", password=PASSWORD)
        account = db.scalar(select(OperatorAccount).where(OperatorAccount.username == username))
        observed = db.scalar(select(identity.account_change_version(account.id)))
        account_id = account.id

    missing = admin.post(
        f"/operators/{username}",
        headers={"Accept": "application/json"},
        data={"action": "role", "role": "auditor", "csrf_token": admin_token},
    )
    assert missing.status_code == 409

    def change(candidate):
        role, accept = candidate
        with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
            client.cookies.set("session", admin.cookies.get("session"))
            response = client.post(
                f"/operators/{username}",
                headers={"Accept": accept},
                data={
                    "action": "role",
                    "role": role,
                    "csrf_token": admin_token,
                    "observed_version": observed,
                },
            )
            return role, response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(change, (("reviewer", "text/html"), ("auditor", "application/json")))
        )
    assert sorted(status for _, status in results) == [303, 409], results
    winner = next(role for role, status in results if status == 303)
    with sessions() as db:
        assert db.get(OperatorAccount, account_id).role == winner
        events = list(
            db.scalars(
                select(Audit).where(
                    Audit.entity_type == "operator",
                    Audit.entity_id == account_id,
                    Audit.event == "operator_account_role",
                )
            )
        )
        assert len(events) == 1 and events[0].actor == "ci-admin"
    print("PASS: concurrent stale account forms preserve one authorized role change")


def verify_session_expiry_during_lock(sessions):
    """An expiry predicate bound before waiting on a row lock is not sufficient."""
    with sessions() as db:
        manage_account(db, "ci-expiry-race", "create", role="support", password=PASSWORD)
        _, token, wait = managed_login(db, "ci-expiry-race", PASSWORD, "synthetic-expiry")
        assert token and not wait
    digest = identity._digest(token)
    real_clock = identity.utcnow
    clock = [real_clock()]
    expiry = clock[0] + timedelta(minutes=1)
    with sessions() as db:
        row = db.get(OperatorSession, digest)
        row.expires_at = expiry
        db.commit()
    entered = Event()

    def lookup():
        with sessions() as db:
            connection = db.connection()

            def before_execute(conn, cursor, statement, parameters, context, executemany):
                if "operator_sessions" in statement and "FOR SHARE" in statement:
                    entered.set()

            event.listen(connection, "before_cursor_execute", before_execute)
            try:
                return session_account(db, token, lock_mutation=True)
            finally:
                event.remove(connection, "before_cursor_execute", before_execute)

    identity.utcnow = lambda: clock[0]
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with sessions() as blocker:
                blocker.scalar(
                    select(OperatorSession)
                    .where(OperatorSession.token_hash == digest)
                    .with_for_update()
                )
                future = pool.submit(lookup)
                try:
                    assert entered.wait(5)
                    assert not future.done()
                    clock[0] = expiry + timedelta(seconds=1)
                finally:
                    blocker.rollback()
            assert future.result(timeout=10) is None
    finally:
        identity.utcnow = real_clock
    print("PASS: session expiration rechecked after waiting for PostgreSQL session lock")


def verify_expiry_during_business_lock(sessions):
    """A reviewer authorized at entry may expire while the approval lock is held."""
    username = "ci-business-expiry"
    with sessions() as db:
        manage_account(db, username, "create", role="reviewer", password=PASSWORD)
        case = queue_support(db, "Synthetic inquiry", None, None, "ci-business-expiry")
        process_support(db, case)
        approval_id = db.scalar(
            select(Approval.id).where(
                Approval.subject_type == "case", Approval.subject_id == case.id
            )
        )
        account_id = db.scalar(
            select(OperatorAccount.id).where(OperatorAccount.username == username)
        )

    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        csrf_token = sign_in(client, username)
        real_clock = identity.utcnow
        clock = [real_clock()]
        expiry = clock[0] + timedelta(minutes=1)
        with sessions() as db:
            session = db.scalar(
                select(OperatorSession).where(OperatorSession.account_id == account_id)
            )
            session.expires_at = expiry
            db.commit()

        entered = Event()
        bind = sessions.kw["bind"]

        def before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
            if "pg_advisory_xact_lock" in statement:
                entered.set()

        identity.utcnow = lambda: clock[0]
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with sessions() as blocker:
                    lock_approval_lifecycle(blocker, approval_id)
                    event.listen(bind, "before_cursor_execute", before_execute)
                    try:
                        future = pool.submit(
                            client.post,
                            f"/approvals/{approval_id}/decision",
                            data={"decision": "approved", "csrf_token": csrf_token},
                        )
                        assert entered.wait(5)
                        assert not future.done()
                        clock[0] = expiry + timedelta(seconds=1)
                    finally:
                        blocker.rollback()
                        event.remove(bind, "before_cursor_execute", before_execute)
                response = future.result(timeout=10)
                assert response.status_code == 401, response.status_code
            with sessions() as db:
                approval = db.get(Approval, approval_id)
                assert approval.status == "pending" and approval.actor is None
                assert approval.execution_status == "not_started"
                assert (
                    db.scalar(
                        select(Audit.id).where(
                            Audit.entity_type == "approval",
                            Audit.entity_id == approval_id,
                            Audit.event == "approval_approved",
                        )
                    )
                    is None
                )
            assert client.get("/").status_code == 401
        finally:
            identity.utcnow = real_clock
    print("PASS: expired reviewer cannot commit a decision after waiting on the business lock")


def verify_identity_lock_contention(sessions):
    """Contention is a retryable outage, not a failed login or authorized mutation."""
    username = "ci-identity-lock"
    key = "ci-identity-lock-inquiry"
    with sessions() as db:
        manage_account(db, username, "create", role="support", password=PASSWORD)
        account_id = db.scalar(
            select(OperatorAccount.id).where(OperatorAccount.username == username)
        )
        buckets_before = list(db.scalars(select(LoginBucket.key)))
    with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as client:
        login_form = {"username": username, "password": PASSWORD, "csrf_token": token(client)}
        with sessions() as blocker:
            blocker.execute(text("SELECT pg_advisory_xact_lock(607291041)"))
            response = client.post("/login", data=login_form)
            assert response.status_code == 503 and response.headers["Retry-After"] == "5"
            with sessions() as db:
                assert set(db.scalars(select(LoginBucket.key))) == set(buckets_before)
                assert not db.scalar(
                    select(OperatorSession).where(OperatorSession.account_id == account_id)
                )
            blocker.rollback()

        csrf_token = sign_in(client, username)
        inquiry = {
            "csrf_token": csrf_token,
            "request_key": key,
            "message": "Synthetic identity contention inquiry",
        }
        with sessions() as blocker:
            blocker.scalar(
                select(OperatorAccount).where(OperatorAccount.id == account_id).with_for_update()
            )
            response = client.post("/support", data=inquiry)
            assert response.status_code == 503
            with sessions() as db:
                assert not db.scalar(select(Case).where(Case.request_key == key))
            blocker.rollback()
        assert client.post("/support", data=inquiry).status_code == 303
        with sessions() as db:
            assert db.scalar(select(Case).where(Case.request_key == key)).status == "queued"
        worker = client.post(
            "/api/n8n/triage-next", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
        )
        assert worker.status_code == 200 and worker.json()["status"] == "needs_review"
        with sessions() as blocker:
            blocker.scalar(
                select(OperatorSession)
                .where(OperatorSession.account_id == account_id)
                .with_for_update()
            )
            assert client.post("/logout", data={"csrf_token": csrf_token}).status_code == 503
            with sessions() as db:
                assert db.scalar(
                    select(OperatorSession).where(OperatorSession.account_id == account_id)
                )
            blocker.rollback()
        assert client.post("/logout", data={"csrf_token": csrf_token}).status_code == 303
        assert client.get("/").status_code == 401
        with sessions() as db:
            assert not db.scalar(
                select(OperatorSession).where(OperatorSession.account_id == account_id)
            )
    print(
        "PASS: bounded managed identity contention, no failed-login charge or unauthorized mutation"
    )


def verify_global_session_maintenance(sessions, admin, support):
    """Exercise audited maintenance against the isolated PostgreSQL schema."""
    with sessions() as db:
        expected = {}
        for row in db.scalars(select(OperatorSession)):
            expected[row.account_id] = expected.get(row.account_id, 0) + 1
        accounts_before = [
            (row.id, row.username, row.role, row.active, row.password_hash)
            for row in db.scalars(select(OperatorAccount).order_by(OperatorAccount.id))
        ]
        buckets_before = [
            (row.key, row.failures, row.expires_at)
            for row in db.scalars(select(LoginBucket).order_by(LoginBucket.key))
        ]
        expected_summary = {
            "affected_accounts": len(expected),
            "sessions": sum(expected.values()),
        }
        assert expected_summary["sessions"] >= 2
        assert identity.revoke_all_operator_sessions(db, reason="policy_change") == expected_summary
        assert len(list(db.scalars(select(OperatorSession)))) == expected_summary["sessions"]
        existing_audit_ids = set(db.scalars(select(Audit.id)))
        assert (
            identity.revoke_all_operator_sessions(db, reason="policy_change", apply=True)
            == expected_summary
        )
        assert not list(db.scalars(select(OperatorSession)))
        new_events = [row for row in db.scalars(select(Audit)) if row.id not in existing_audit_ids]
        assert len(new_events) == len(expected)
        assert {row.entity_id: row.details["revoked_sessions"] for row in new_events} == expected
        assert all(
            row.event == "operator_account_revoke"
            and row.actor == "deployment_admin"
            and row.details["reason"] == "policy_change"
            for row in new_events
        )
        assert [
            (row.id, row.username, row.role, row.active, row.password_hash)
            for row in db.scalars(select(OperatorAccount).order_by(OperatorAccount.id))
        ] == accounts_before
        assert [
            (row.key, row.failures, row.expires_at)
            for row in db.scalars(select(LoginBucket).order_by(LoginBucket.key))
        ] == buckets_before
        assert identity.revoke_all_operator_sessions(db, reason="policy_change", apply=True) == {
            "affected_accounts": 0,
            "sessions": 0,
        }
        assert len(list(db.scalars(select(Audit)))) == len(existing_audit_ids) + len(expected)
    assert admin.get("/operators").status_code == 401
    assert support.get("/").status_code == 401
    sign_in(admin, "ci-admin")
    assert admin.get("/operators").status_code == 200
    print(
        "PASS: PostgreSQL maintenance revokes old sessions, preserves login budgets and accounts, audits actual deletions, and permits fresh authorized login"
    )


def verify_identity_maintenance_window(sessions):
    """Competing logins cannot recreate sessions during approved maintenance."""

    def login_attempt(_index):
        with sessions() as db:
            account, token, wait = managed_login(
                db, "ci-admin", PASSWORD, "synthetic-maintenance-window"
            )
            return bool(account), bool(token), wait

    def pause():
        with sessions() as db:
            return identity.operator_maintenance(
                db, action="pause", reason="policy_change", minutes=5, apply=True
            )

    # Race fresh logins against a serialized pause. A login before the pause
    # must be revoked; a login after it must not create a session.
    with ThreadPoolExecutor(max_workers=5) as pool:
        logins = [pool.submit(login_attempt, index) for index in range(4)]
        paused = pool.submit(pause)
        assert paused.result()["remaining_seconds"] == 300
        for future in logins:
            future.result()
    with sessions() as db:
        assert not list(db.scalars(select(OperatorSession)))
        assert identity.maintenance_wait(db, utcnow()) > 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(login_attempt, range(8)))
    assert all(not account and not token and wait > 0 for account, token, wait in outcomes)
    with sessions() as db:
        assert not list(db.scalars(select(OperatorSession)))
        identity.operator_maintenance(db, action="resume", reason="policy_change", apply=True)
        assert identity.maintenance_wait(db, utcnow()) == 0
    assert login_attempt(0) == (True, True, 0)
    print("PASS: PostgreSQL maintenance atomically revokes sessions and denies new login")


def run():
    if (
        os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1"
        or not settings.managed_identity
        or engine.dialect.name != "postgresql"
        or os.environ.get("POPIFY_ENV") != "production"
        or settings.shopify_webhook_secret != "synthetic-ci-only-shopify-signature-secret"
        or settings.shopify_store_domain != "demo.myshopify.com"
        or settings.llm_mode != "mock"
        or settings.openai_api_key
        or settings.shopify_admin_token
        or settings.allow_external_ai
    ):
        raise RuntimeError(
            "Requires disposable PostgreSQL, synthetic signing configuration and mock-only managed identity."
        )
    schema = "production_identity_" + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))
    isolated = create_engine(
        settings.database_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = sessionmaker(isolated, expire_on_commit=False)

    def override():
        with sessions() as db:
            yield db

    main.app.dependency_overrides[get_db] = override
    try:
        migrate(isolated)
        with TestClient(main.app, base_url="https://testserver", follow_redirects=False) as admin:
            assert admin.get("/ready").status_code == 503
            with sessions() as db:
                for role in ("admin", "support", "reviewer", "auditor"):
                    manage_account(db, "ci-" + role, "create", role=role, password=PASSWORD)
            assert admin.get("/ready").status_code == 200
            latest = migration_paths()[-1].name
            with sessions() as db:
                db.execute(text("DELETE FROM schema_migrations WHERE version=:v"), {"v": latest})
                db.commit()
            assert admin.get("/ready").status_code == 503
            with sessions() as db:
                db.execute(
                    text("INSERT INTO schema_migrations(version) VALUES (:v)"), {"v": latest}
                )
                db.commit()
            assert admin.get("/ready").status_code == 200
            print(
                "PASS: managed readiness rejects missing migration ledger entry on actual migrated schema"
            )
            admin_token = sign_in(admin, "ci-admin")
            operators = admin.get("/operators")
            assert operators.status_code == 200
            assert "script-src 'self'" in operators.headers["Content-Security-Policy"]
            assert "unsafe-inline" not in operators.headers["Content-Security-Policy"]
            assert admin.get("/docs").status_code == 404
            assert admin.get("/demo").status_code == 404
            assert (
                admin.post("/api/demo/order", data={"csrf_token": admin_token}).status_code == 404
            )
            support = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
            support_token = sign_in(support, "ci-support")
            assert (
                support.post(
                    "/support",
                    headers={"Sec-Fetch-Site": "cross-site"},
                    data={
                        "csrf_token": support_token,
                        "message": "Synthetic blocked",
                        "request_key": "cross-site",
                    },
                ).status_code
                == 403
            )
            response = support.post(
                "/support",
                data={
                    "csrf_token": support_token,
                    "message": "Where is my synthetic order?",
                    "request_key": "production-identity-test",
                },
            )
            assert response.status_code == 303
            worker = admin.post(
                "/api/n8n/triage-next", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
            )
            assert worker.status_code == 200 and worker.json()["status"] == "needs_review"
            with sessions() as db:
                case = db.scalar(select(Case).where(Case.request_key == "production-identity-test"))
                approval = db.scalar(
                    select(Approval).where(
                        Approval.subject_id == case.id, Approval.proposed_action == "send_reply"
                    )
                )
                approval_id = approval.id
                event = db.scalar(
                    select(Audit).where(
                        Audit.entity_type == "case",
                        Audit.entity_id == case.id,
                        Audit.event == "inquiry_queued",
                    )
                )
                assert event.actor == "ci-support"
            decision_url = f"/approvals/{approval_id}/decision"
            assert (
                support.post(
                    decision_url, data={"csrf_token": support_token, "decision": "approved"}
                ).status_code
                == 403
            )
            reviewer = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
            reviewer_token = sign_in(reviewer, "ci-reviewer")
            assert (
                reviewer.post(
                    decision_url, data={"csrf_token": reviewer_token, "decision": "approved"}
                ).status_code
                == 303
            )
            action_worker = admin.post(
                "/api/n8n/delayed-exceptions", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
            )
            assert action_worker.status_code == 200
            with sessions() as db:
                approval = db.get(Approval, approval_id)
                execution = db.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{approval_id}"
                    )
                )
                assert approval.actor == "ci-reviewer" and approval.status == "approved"
                assert execution and execution.state == "succeeded"
            verify_mutation_revocation_order(sessions)
            verify_admin_logout_order(sessions)
            verify_account_version_contention(sessions, admin, admin_token)
            verify_session_expiry_during_lock(sessions)
            verify_expiry_during_business_lock(sessions)
            verify_identity_lock_contention(sessions)
            verify_delivery_batches(sessions)
            verify_support_batches(sessions)
            verify_worker_lock_contention(sessions)
            verify_delayed_scan_contention(sessions)
            verify_signed_event_contention(sessions)
            verify_admission_recovery(sessions)
            verify_order_pilot(sessions, admin, reviewer, reviewer_token)
            verify_recovery(sessions, admin, support, support_token, reviewer, reviewer_token)
            cookie = reviewer.cookies.get("session")
            with sessions() as db:
                account = db.scalar(
                    select(OperatorAccount).where(OperatorAccount.username == "ci-reviewer")
                )
                observed = db.scalar(select(identity.account_change_version(account.id)))
            assert (
                admin.post(
                    "/operators/ci-reviewer",
                    data={
                        "action": "revoke",
                        "csrf_token": admin_token,
                        "observed_version": observed,
                    },
                ).status_code
                == 303
            )
            replay = TestClient(main.app, base_url="https://testserver", follow_redirects=False)
            replay.cookies.set("session", cookie)
            assert replay.get("/").status_code == 401
            verify_global_session_maintenance(sessions, admin, support)
            verify_identity_maintenance_window(sessions)
        print(
            "PASS: production configuration, secure cookie attributes, PostgreSQL-backed roles, attributable triage and approval, mock execution and session revocation"
        )
    finally:
        main.app.dependency_overrides.pop(get_db, None)
        isolated.dispose()
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))


if __name__ == "__main__":
    run()
    verify_runtime_role()
