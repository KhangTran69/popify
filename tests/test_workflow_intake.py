"""Workflows: signed Shopify intake, delivery queue and delay-scan workflow tests."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models import (
    Approval,
    Audit,
    Case,
    Delivery,
    Order,
    utcnow,
)
from app.services import (
    as_utc,
    process_delivery,
    verify_shopify,
)
from tests.workflows_common import (  # noqa: F401 - shared engine, client and helpers
    TestingSession,
    clean_database,
    client,
    create_approval,
    make_ambiguous_approval,
    run_due,
    sig,
    sign_in,
)


def test_signed_webhook_duplicate_and_bad_signature(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    raw = json.dumps(
        {
            "id": 1,
            "name": "#1",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    ).encode()
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw),
        "X-Shopify-Webhook-Id": "delivery-1",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
    }
    r = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
    assert r.status_code == 202
    delivery_id = r.json()["delivery_id"]
    r = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
    assert r.status_code == 200
    assert r.json() == {"received": True, "duplicate": True, "delivery_id": delivery_id}
    changed = json.dumps({**json.loads(raw), "name": "#DIFFERENT"}).encode()
    conflict = client.post(
        "/webhooks/shopify/orders",
        content=changed,
        headers={**headers, "X-Shopify-Hmac-SHA256": sig(changed)},
    )
    assert conflict.status_code == 409 and "#DIFFERENT" not in conflict.text
    assert (
        client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={**headers, "X-Shopify-Topic": "orders/updated"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={"X-Shopify-Hmac-SHA256": "wrong"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": sig(raw),
                "X-Shopify-Shop-Domain": "demo.myshopify.com",
            },
        ).status_code
        == 400
    )
    with TestingSession() as db:
        delivery = db.scalar(select(Delivery).where(Delivery.webhook_id == "delivery-1"))
        assert delivery.status == "received" and delivery.payload["name"] == "#1"
        conflicts = list(
            db.scalars(
                select(Audit).where(
                    Audit.entity_id == delivery.id,
                    Audit.entity_type == "delivery",
                    Audit.event == "delivery_id_conflict",
                )
            )
        )
        assert len(conflicts) == 2 and all(
            "#DIFFERENT" not in str(event.details) for event in conflicts
        )
        assert db.scalar(select(Order).where(Order.external_id == "1")) is None
        process_delivery(db, delivery.id)
        process_delivery(db, delivery.id)
        assert db.scalar(select(Order).where(Order.external_id == "1")) is not None
        assert len(db.scalars(select(Order).where(Order.external_id == "1")).all()) == 1
        assert verify_shopify(raw, sig(raw, "test-secret"))


def test_isolated_preview_blocks_workflow_and_webhook_routes(monkeypatch):
    monkeypatch.setattr(settings, "preview_mode", True)
    for path in ("/api/n8n/order-intake", "/webhooks/shopify/orders"):
        response = client.post(path)
        assert response.status_code == 409
        assert "disabled in the isolated preview" in response.json()["detail"]


def test_delayed_order_scan_is_bounded_and_continues_without_starvation():
    with TestingSession() as db:
        for i in range(105):
            db.add(
                Order(
                    shop_domain="scan.test",
                    external_id=f"scan-{i}",
                    order_number=f"#SCAN-{i}",
                    email="scan@example.test",
                    currency="USD",
                    total="1.00",
                    fulfillment_status="unfulfilled",
                    financial_status="paid",
                    created_at=utcnow() - timedelta(days=3),
                    source_updated_at=utcnow(),
                    payload={},
                )
            )
        db.commit()
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    first = client.post("/api/n8n/delayed-exceptions", headers=headers).json()
    assert (
        first["open_delayed_orders"] == 100
        and first["new_exceptions"] == 100
        and first["delayed_scan_has_more"] is True
    )
    second = client.post("/api/n8n/delayed-exceptions", headers=headers).json()
    assert (
        second["open_delayed_orders"] == 5
        and second["new_exceptions"] == 5
        and second["delayed_scan_has_more"] is False
    )
    third = client.post("/api/n8n/delayed-exceptions", headers=headers).json()
    assert third["new_exceptions"] == 0 and third["open_delayed_orders"] == 0
    with TestingSession() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(Approval)
                .where(Approval.proposed_action == "review_delayed_order")
            )
            == 105
        )


def test_out_of_order_event_does_not_overwrite():
    with TestingSession() as db:
        old = {
            "id": 2,
            "name": "#2",
            "total_price": "12",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        new = {
            "id": 2,
            "name": "#2",
            "total_price": "99",
            "updated_at": "2026-01-02T00:00:00Z",
        }
        d1 = Delivery(
            webhook_id="old",
            topic="orders/updated",
            shop_domain="demo.myshopify.com",
            payload=old,
        )
        db.add(d1)
        db.commit()
        db.refresh(d1)
        process_delivery(db, d1.id)
        d2 = Delivery(
            webhook_id="new",
            topic="orders/updated",
            shop_domain="demo.myshopify.com",
            payload=new,
        )
        db.add(d2)
        db.commit()
        db.refresh(d2)
        process_delivery(db, d2.id)
        d3 = Delivery(
            webhook_id="late",
            topic="orders/updated",
            shop_domain="demo.myshopify.com",
            payload=old,
        )
        db.add(d3)
        db.commit()
        db.refresh(d3)
        process_delivery(db, d3.id)
        order = db.scalar(select(Order).where(Order.external_id == "2"))
        assert order.total == "99"


def test_exhausted_delivery_visible_and_manual_retry(monkeypatch):
    monkeypatch.setattr(settings, "max_delivery_attempts", 3)
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="poison",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={"name": "missing id"},
            status="received",
        )
        db.add(delivery)
        db.commit()
        db.refresh(delivery)
        for _ in range(3):
            delivery.next_attempt_at = None
            db.commit()
            result = process_delivery(db, delivery.id)
        assert result["status"] == "failed"
        assert delivery.status == "exhausted" and delivery.attempts == 3
        delivery.payload = {
            "id": "recovered-1",
            "name": "#RECOVERED",
            "updated_at": "2026-10-01T00:00:00Z",
        }
        delivery.status = "received"
        delivery.next_attempt_at = None
        db.commit()
        result = process_delivery(db, delivery.id)
        assert (
            result["status"] == "processed"
            and delivery.status == "processed"
            and delivery.attempts == 4
        )
        assert db.scalar(select(Order).where(Order.external_id == "recovered-1")) is not None


def test_delivery_retry_requires_operator():
    assert (
        client.post(
            "/deliveries/1/retry", data={"csrf_token": "x"}, follow_redirects=False
        ).status_code
        == 401
    )


def test_authenticated_dashboard_and_failed_delivery_detail_render():
    import re

    page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)', page.text).group(1)
    signed = client.post(
        "/login",
        data={
            "username": settings.operator_username,
            "password": settings.operator_password,
            "csrf_token": token,
        },
        follow_redirects=True,
    )
    assert signed.status_code == 200 and "Commerce operations" in signed.text
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="visible-failure",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={},
            status="exhausted",
            attempts=3,
            error="ValueError",
        )
        db.add(delivery)
        db.commit()
        db.refresh(delivery)
        delivery_id = delivery.id
    dashboard = client.get("/")
    detail = client.get(f"/deliveries/{delivery_id}")
    assert (
        "Receipt to persistence" in dashboard.text
        and "visible-failure" in client.get("/queues/deliveries?status=exhausted").text
    )
    assert detail.status_code == 200 and "Queue delivery retry" in detail.text


def test_failed_delivery_waits_until_due(monkeypatch):
    with TestingSession() as db:
        d = Delivery(
            webhook_id="not-due",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={},
            status="failed",
            attempts=1,
            next_attempt_at=utcnow() + timedelta(hours=1),
        )
        db.add(d)
        db.commit()
    response = client.post(
        "/api/n8n/process-next", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
    )
    assert response.json()["status"] == "idle"


def test_retry_after_lower_bound_and_cap():
    from app.services import retry_delay

    assert retry_delay(1, 120) >= 120
    assert retry_delay(50) == 3600


@pytest.mark.parametrize("kind", ["delivery", "case", "approval"])
def test_manual_requeue_preserves_backoff_and_repeated_click_is_safe(kind):

    token = sign_in()
    deadline = utcnow() + timedelta(minutes=5)
    with TestingSession() as db:
        if kind == "delivery":
            row = Delivery(
                webhook_id="manual-delay",
                topic="orders/create",
                shop_domain="demo.myshopify.com",
                payload={},
                status="failed",
                attempts=1,
                next_attempt_at=deadline,
            )
            prefix = "deliveries"
        elif kind == "case":
            row = Case(
                message="Please help",
                status="failed",
                attempts=1,
                next_attempt_at=deadline,
            )
            prefix = "cases"
        else:
            db.add(Order(id=99, external_id="manual-delay", order_number="#99"))
            row = Approval(
                kind="exception",
                subject_type="order",
                subject_id=99,
                proposed_action="review_delayed_order",
                status="approved",
                execution_status="retryable",
                attempts=1,
                next_attempt_at=deadline,
            )
            prefix = "approvals"
        db.add(row)
        db.commit()
        record_id = row.id
        model = type(row)
    endpoint = f"/{prefix}/{record_id}/retry"
    assert (
        client.post(endpoint, data={"csrf_token": token}, follow_redirects=False).status_code == 303
    )
    assert (
        client.post(endpoint, data={"csrf_token": token}, follow_redirects=False).status_code == 409
    )
    with TestingSession() as db:
        row = db.get(model, record_id)
        assert as_utc(row.next_attempt_at) == deadline
        assert row.attempts == 1
    worker = {
        "delivery": "process-next",
        "case": "triage-next",
        "approval": "delayed-exceptions",
    }[kind]
    result = client.post(
        "/api/n8n/" + worker, headers={"X-N8N-Secret": settings.n8n_webhook_secret}
    )
    assert result.status_code == 200
    with TestingSession() as db:
        assert db.get(model, record_id).attempts == 1


def test_worker_cannot_retry_exhausted_delivery_without_requeue():
    with TestingSession() as db:
        d = Delivery(
            webhook_id="exhausted-guard",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={"id": "no-auto", "updated_at": utcnow().isoformat()},
            status="exhausted",
            attempts=3,
        )
        db.add(d)
        db.commit()
        assert process_delivery(db, d.id)["status"] == "exhausted"
        assert d.attempts == 3


def test_missing_source_timestamp_cannot_overwrite_order_and_created_time_is_stable():
    from app.services import normalize_order

    with pytest.raises(ValueError):
        normalize_order({"id": "unsafe-update"})
    with TestingSession() as db:
        created = utcnow() - timedelta(days=4)
        order = Order(
            external_id="stable-created",
            order_number="#STABLE",
            created_at=created,
            source_updated_at=created,
            payload={},
        )
        db.add(order)
        db.commit()
        d = Delivery(
            webhook_id="stable-update",
            topic="orders/updated",
            shop_domain="demo.myshopify.com",
            payload={
                "id": "stable-created",
                "updated_at": utcnow().isoformat(),
                "fulfillment_status": "fulfilled",
            },
        )
        db.add(d)
        db.commit()
        assert process_delivery(db, d.id)["status"] == "processed"
        assert as_utc(order.created_at) == as_utc(created)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id":1,"id":2,"updated_at":"2026-01-01T00:00:00Z"}',
        b'{"id":1,"metadata":{"duplicate":1,"duplicate":2}}',
        b'{"id":1,"metadata":NaN}',
    ],
)
def test_signed_ambiguous_json_is_not_persisted(monkeypatch, raw):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    response = client.post(
        "/webhooks/shopify/orders",
        content=raw,
        headers={
            "X-Shopify-Hmac-SHA256": sig(raw),
            "X-Shopify-Webhook-Id": "ambiguous-json",
            "X-Shopify-Shop-Domain": "demo.myshopify.com",
        },
    )
    assert response.status_code == 400
    with TestingSession() as db:
        assert db.scalar(select(Delivery).where(Delivery.webhook_id == "ambiguous-json")) is None


def test_repeated_signed_webhook_headers_are_rejected(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    raw = b'{"id":1,"updated_at":"2026-01-01T00:00:00Z"}'
    headers = [
        ("X-Shopify-Hmac-SHA256", sig(raw)),
        ("X-Shopify-Webhook-Id", "duplicate-header"),
        ("X-Shopify-Shop-Domain", "demo.myshopify.com"),
        ("X-Shopify-Shop-Domain", "different.myshopify.com"),
    ]
    response = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
    assert response.status_code == 400
    with TestingSession() as db:
        assert db.scalar(select(Delivery).where(Delivery.webhook_id == "duplicate-header")) is None


def test_durable_receipt_does_not_require_post_commit_refresh(monkeypatch):
    from sqlalchemy.orm import Session

    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", False)

    def unavailable(*args, **kwargs):
        raise AssertionError("Post-commit refresh must not be required")

    monkeypatch.setattr(Session, "refresh", unavailable)
    raw = b'{"id":1,"updated_at":"2026-01-01T00:00:00Z"}'
    response = client.post(
        "/webhooks/shopify/orders",
        content=raw,
        headers={
            "X-Shopify-Hmac-SHA256": sig(raw),
            "X-Shopify-Webhook-Id": "no-refresh",
            "X-Shopify-Shop-Domain": "demo.myshopify.com",
        },
    )
    assert response.status_code == 202
    with TestingSession() as db:
        assert db.get(Delivery, response.json()["delivery_id"]).webhook_id == "no-refresh"


@pytest.mark.parametrize(
    "path",
    [
        "/api/n8n/process-delivery/1",
        "/api/n8n/process-next",
        "/api/n8n/triage-next",
        "/api/n8n/delayed-exceptions",
        "/api/support",
    ],
)
def test_repeated_worker_secret_is_rejected(path):
    secret = settings.n8n_webhook_secret
    response = client.post(
        path,
        headers=[("X-N8N-Secret", secret), ("X-N8N-Secret", secret)],
        json={"message": "Synthetic inquiry"},
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "url",
    [
        "ftp://n8n.test",
        "http://operator:synthetic-secret@n8n.test",
        "http://n8n.test/webhook",
        "http://n8n.test?token=synthetic-secret",
        "http://n8n.test/#fragment",
        "http://n8n.test:invalid",
        "http://n8n.test\\other",
    ],
)
def test_worker_url_rejects_ambiguous_or_credential_bearing_origins(url):
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError) as exc:
        Settings(n8n_base_url=url)
    assert "synthetic-secret" not in str(exc.value)


def test_worker_origin_accepts_internal_http_and_canonicalizes_slash():
    from app.config import Settings

    assert Settings(n8n_base_url="http://n8n:5678/").n8n_base_url == "http://n8n:5678"


def test_synthetic_shopify_event_headers_replay_and_minimized_payload(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    body = {
        "id": 987,
        "name": "#SYNTHETIC",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "shipping_address": {"address1": "Synthetic private fixture"},
    }
    raw = json.dumps(body).encode()
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw),
        "X-Shopify-Webhook-Id": "synthetic-webhook",
        "X-Shopify-Event-Id": "synthetic-event",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
        "X-Shopify-Topic": "orders/create",
    }
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 202
    conflict = client.post(
        "/webhooks/shopify/orders",
        content=raw,
        headers={**headers, "X-Shopify-Event-Id": "different-event"},
    )
    assert conflict.status_code == 409
    assert (
        client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={**headers, "X-Shopify-Shop-Domain": "other.myshopify.com"},
        ).status_code
        == 403
    )
    # An event redelivered under a new delivery ID cannot overwrite the order
    # at the same source timestamp. No claim of real Shopify event semantics.
    duplicate = client.post(
        "/webhooks/shopify/orders",
        content=raw,
        headers={**headers, "X-Shopify-Webhook-Id": "synthetic-redelivery"},
    )
    assert duplicate.status_code == 202
    with TestingSession() as db:
        rows = list(db.scalars(select(Delivery).order_by(Delivery.id)))
        assert len(rows) == 2
        assert {row.event_id for row in rows} == {"synthetic-event"}
        assert all("shipping_address" not in row.payload for row in rows)
        for row in rows:
            assert process_delivery(db, row.id)["status"] == "processed"
        assert db.scalar(select(func.count()).select_from(Order)) == 1
        order = db.scalar(select(Order))
        assert order.order_number == "#SYNTHETIC"
        assert "shipping_address" not in order.payload
        assert db.scalar(select(func.count()).where(Audit.event == "stale_event_ignored")) == 1


@pytest.mark.parametrize("direct", [False, True])
def test_persisted_delivery_retry_respects_reduced_budget(monkeypatch, direct):
    monkeypatch.setattr(settings, "max_delivery_attempts", 1)
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="budget-reduced",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={"id": "budget-reduced", "created_at": "2026-01-01T00:00:00Z"},
            status="failed",
            attempts=1,
            next_attempt_at=utcnow() - timedelta(seconds=1),
        )
        db.add(delivery)
        db.commit()
        delivery_id = delivery.id

    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    path = f"/api/n8n/process-delivery/{delivery_id}" if direct else "/api/n8n/process-next"
    response = client.post(path, headers=headers)
    assert response.status_code == 200 and response.json()["status"] == "exhausted"
    with TestingSession() as db:
        delivery = db.get(Delivery, delivery_id)
        assert delivery.status == "exhausted" and delivery.attempts == 1
        assert delivery.next_attempt_at is None
        assert db.scalar(select(Audit).where(Audit.event == "delivery_retry_budget_exhausted"))
        assert not db.scalar(select(Order).where(Order.external_id == "budget-reduced"))
        # The existing admin retry transition permits one explicitly queued attempt.
        delivery.status = "received"
        db.commit()
        assert process_delivery(db, delivery_id)["status"] == "processed"
        assert delivery.attempts == 2


def test_event_identity_rejects_conflicting_payload_under_new_delivery_id(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    original = {
        "id": "event-original",
        "name": "#ORIGINAL",
        "updated_at": "2026-01-01T00:00:00Z",
    }

    def send(payload, delivery, topic="orders/create"):
        raw = json.dumps(payload).encode()
        return client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": sig(raw),
                "X-Shopify-Webhook-Id": delivery,
                "X-Shopify-Event-Id": "event-identity",
                "X-Shopify-Shop-Domain": "demo.myshopify.com",
                "X-Shopify-Topic": topic,
            },
        )

    assert send(original, "event-first").status_code == 202
    changed = {**original, "id": "event-conflict", "updated_at": "2026-01-02T00:00:00Z"}
    assert send(changed, "event-second").status_code == 409
    assert send(original, "event-redelivery").status_code == 202
    assert send(changed, "event-other-topic", "orders/updated").status_code == 202
    with TestingSession() as db:
        deliveries = list(db.scalars(select(Delivery).order_by(Delivery.id)))
        assert len(deliveries) == 3
        assert db.scalar(select(func.count()).where(Audit.event == "event_id_conflict")) == 1
        for delivery in deliveries:
            assert process_delivery(db, delivery.id)["status"] == "processed"
        assert db.scalar(select(func.count()).select_from(Order)) == 2


def test_delivery_failure_logs_do_not_export_caller_identifier(caplog):
    marker = "synthetic-private-delivery-identifier"
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id=marker,
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={"id": "synthetic"},  # Missing required timestamp.
        )
        db.add(delivery)
        db.commit()
        assert process_delivery(db, delivery.id)["status"] == "failed"
        evidence = db.scalar(select(Audit).where(Audit.event == "delivery_processing_failed"))
        assert evidence.correlation_id == marker
    assert "delivery_processing_failed" in caplog.text
    assert marker not in caplog.text


def test_new_signed_receipt_logs_complete_bounded_phase_timings(monkeypatch):
    from app import main

    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    logs = []
    monkeypatch.setattr(main.log, "info", lambda message: logs.append(json.loads(message)))
    raw = json.dumps({"id": "synthetic-phase-id", "name": "#private-phase-name"}).encode()
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw),
        "X-Shopify-Webhook-Id": "private-phase-delivery",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
    }
    response = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
    assert response.status_code == 202
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 200
    requests = [item for item in logs if item.get("event") == "http_request"]
    assert len(requests) == 2
    phases = requests[0]["webhook_phases_ms"]
    assert set(phases) == {
        "middleware_entry",
        "admission",
        "body_receive_and_buffer",
        "buffer_to_body_replay",
        "body_replay_to_ready",
        "dependency_and_worker_wait",
        "signature_and_validation",
        "db_checkout_and_lock_policy",
        "delivery_lookup",
        "event_replay_check",
        "delivery_insert",
        "audit_staging",
        "audit_flush",
        "database_commit",
        "response_headers",
    }
    assert all(value >= 0 for value in phases.values())
    assert abs(sum(phases.values()) - requests[0]["duration_ms"]) <= 1
    assert "webhook_phases_ms" not in requests[1]
    encoded = json.dumps(requests)
    assert "private-phase" not in encoded and "synthetic-phase-id" not in encoded


def test_equal_source_timestamp_conflict_preserves_order_and_safe_evidence(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    original = {
        "id": "synthetic-tied-order",
        "name": "#TIED",
        "email": "original@example.test",
        "total_price": "12.00",
        "updated_at": "2026-01-01T00:00:00Z",
    }

    def send(payload, key):
        raw = json.dumps(payload).encode()
        response = client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": sig(raw),
                "X-Shopify-Webhook-Id": key,
                "X-Shopify-Shop-Domain": "demo.myshopify.com",
                "X-Shopify-Topic": "orders/updated",
            },
        )
        assert response.status_code == 202
        delivery_id = response.json()["delivery_id"]
        with TestingSession() as db:
            assert process_delivery(db, delivery_id)["status"] == "processed"
        return delivery_id

    send(original, "tied-original")
    # Equal instant, different offset and omitted facts are not conflicts.
    send(
        {"id": original["id"], "updated_at": "2026-01-01T08:00:00+08:00"},
        "tied-partial",
    )
    send({**original, "updated_at": "2025-12-31T23:59:59Z"}, "older")
    conflict_id = send(
        {**original, "email": "changed@example.test", "total_price": "99.00"},
        "tied-conflict",
    )
    with TestingSession() as db:
        order = db.scalar(select(Order))
        assert order.email == original["email"] and order.total == "12.00"
        order_id = order.id
        assert db.get(Delivery, conflict_id).status == "processed"
        events = list(db.scalars(select(Audit).where(Audit.event == "source_timestamp_conflict")))
        assert {(event.entity_type, event.entity_id) for event in events} == {
            ("order", order_id),
            ("delivery", conflict_id),
        }
        assert all(event.details == {"differing_fields": ["email", "total"]} for event in events)
        assert db.scalar(select(func.count()).where(Audit.event == "stale_event_ignored")) == 3
        assert db.scalar(select(Approval)) is None
        assert process_delivery(db, conflict_id)["status"] == "duplicate"
    denied = client.get("/queues/deliveries?status=source_conflict", follow_redirects=False)
    assert denied.status_code in (302, 303, 401)
    sign_in()
    dashboard = client.get("/")
    assert "1 receipts with recorded source timestamp conflicts" in dashboard.text
    filtered = client.get("/queues/deliveries?status=source_conflict")
    assert filtered.status_code == 200
    assert "1 matching records" in filtered.text
    assert "tied-conflict" in filtered.text
    assert "tied-partial" not in filtered.text
    assert "Historical evidence" in dashboard.text
    assert "not proof that a conflict remains unresolved" in filtered.text
    assert "changed@example.test" not in filtered.text
    no_match = client.get("/queues/deliveries?status=source_conflict&q=tied-partial")
    assert "0 matching records" in no_match.text
    detail = client.get(
        f"/deliveries/{conflict_id}?from_queue=deliveries&status=source_conflict&page=1"
    )
    assert "/queues/deliveries?status=source_conflict" in detail.text
    for path in (f"/orders/{order_id}", f"/deliveries/{conflict_id}"):
        page = client.get(path)
        assert page.status_code == 200
        assert "Conflicting facts at the same source timestamp" in page.text
        assert "did not overwrite the saved order" in page.text
    # A genuinely newer signed event still updates the saved order.
    send({**original, "total_price": "22.00", "updated_at": "2026-01-02T00:00:00Z"}, "newer")
    with TestingSession() as db:
        assert db.get(Order, order_id).total == "22.00"
        assert (
            db.scalar(select(func.count()).where(Audit.event == "source_timestamp_conflict")) == 2
        )
    assert "1 matching records" in client.get("/queues/deliveries?status=source_conflict").text


def test_selected_store_change_blocks_old_queued_receipt_without_mutation(monkeypatch):
    from app.operations import operational_snapshot
    from app.workers import process_next_delivery

    monkeypatch.setattr(settings, "shopify_store_domain", "selected.myshopify.com")
    with TestingSession() as db:
        old = Delivery(
            webhook_id="old-store-receipt",
            topic="orders/create",
            shop_domain="previous.myshopify.com",
            payload={"id": "old", "created_at": "2026-01-01T00:00:00Z"},
        )
        current = Delivery(
            webhook_id="selected-store-receipt",
            topic="orders/create",
            shop_domain="selected.myshopify.com",
            payload={"id": "current", "created_at": "2026-01-01T00:00:00Z"},
        )
        db.add_all([old, current])
        db.commit()
        assert process_delivery(db, old.id) == {"status": "scope_blocked"}
        assert old.status == "received" and old.attempts == 0
        assert process_next_delivery(db)["status"] == "processed"
        assert process_next_delivery(db)["status"] == "idle"
        assert db.scalar(select(func.count()).select_from(Order)) == 1
        snapshot = operational_snapshot(db)
        assert "selected_store_scope_conflict" in {alert["code"] for alert in snapshot["alerts"]}
        assert "previous.myshopify.com" not in json.dumps(snapshot)
        monkeypatch.setattr(settings, "shopify_store_domain", "")
        assert "selected_store_scope_conflict" in operational_snapshot(db)["preserve_codes"]


def test_failed_receipt_rechecks_scope_before_recording_retry(monkeypatch):
    from app.services import intake

    monkeypatch.setattr(settings, "shopify_store_domain", "selected.myshopify.com")

    def fail_after_scope_change(*_args):
        monkeypatch.setattr(settings, "shopify_store_domain", "other.myshopify.com")
        raise ValueError("synthetic failure")

    monkeypatch.setattr(intake, "normalize_order", fail_after_scope_change)
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="scope-changed-during-failure",
            topic="orders/create",
            shop_domain="selected.myshopify.com",
            payload={"id": "synthetic-order", "created_at": "2026-01-01T00:00:00Z"},
        )
        db.add(delivery)
        db.commit()
        assert process_delivery(db, delivery.id) == {"status": "scope_blocked"}
        assert delivery.status == "received" and delivery.attempts == 0
        assert delivery.error is None and delivery.next_attempt_at is None
        assert db.scalar(select(Order)) is None
        assert db.scalar(select(Audit)) is None


def test_locked_receipts_refresh_cached_state_and_preserve_newer_order():
    from scripts.verify_postgres import verify_cached_receipt_state

    verify_cached_receipt_state(TestingSession)


def test_newer_signed_partial_update_preserves_omitted_order_facts(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")

    def receive(key, payload, topic):
        raw = json.dumps(payload).encode()
        headers = {
            "X-Shopify-Hmac-SHA256": sig(raw),
            "X-Shopify-Webhook-Id": key,
            "X-Shopify-Shop-Domain": "demo.myshopify.com",
            "X-Shopify-Topic": topic,
            "X-Shopify-Event-Id": key,
        }
        response = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
        assert response.status_code == 202
        assert (
            client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 200
        )
        return response.json()["delivery_id"]

    initial = {
        "id": "partial-order",
        "name": "#PARTIAL",
        "email": "synthetic@example.test",
        "currency": "PHP",
        "total_price": "1200.00",
        "financial_status": "paid",
        "fulfillment_status": "unfulfilled",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    update = {
        "id": "partial-order",
        "updated_at": "2026-01-02T00:00:00Z",
        "fulfillment_status": "fulfilled",
        "shipping_address": {"address1": "Synthetic excluded field"},
    }
    first = receive("partial-first", initial, "orders/create")
    second = receive("partial-second", update, "orders/updated")
    with TestingSession() as db:
        assert process_delivery(db, first)["status"] == "processed"
        assert process_delivery(db, second)["status"] == "processed"
        order = db.scalar(select(Order).where(Order.external_id == "partial-order"))
        assert order.order_number == "#PARTIAL"
        assert order.email == "synthetic@example.test"
        assert order.currency == "PHP" and order.total == "1200.00"
        assert order.financial_status == "paid" and order.fulfillment_status == "fulfilled"
        assert order.created_at.date().isoformat() == "2026-01-01"
        assert order.source_updated_at.date().isoformat() == "2026-01-02"
        assert order.payload == {k: v for k, v in update.items() if k != "shipping_address"}
    clear = receive(
        "partial-clear",
        {"id": "partial-order", "updated_at": "2026-01-03T00:00:00Z", "email": None},
        "orders/updated",
    )
    stale = receive("partial-stale", initial, "orders/updated")
    with TestingSession() as db:
        assert process_delivery(db, clear)["status"] == "processed"
        assert process_delivery(db, stale)["status"] == "processed"
        order = db.scalar(select(Order).where(Order.external_id == "partial-order"))
        assert order.email is None
        assert order.order_number == "#PARTIAL" and order.fulfillment_status == "fulfilled"
        assert order.total == "1200.00" and order.financial_status == "paid"
