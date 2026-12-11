import re

from app import main
from app.config import settings
from app.db import get_db
from app.observability import _line
from tests.conftest import client, override_db
from tests.workflows_common import sig


def test_ready_reports_database_readiness():
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_metrics_is_content_free_and_parseable():
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE popify_pending_approvals gauge" in response.text
    for line in response.text.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            assert re.fullmatch(r"[-+]?\d+(\.\d+)?", value), line
    assert "@" not in response.text and "example.test" not in response.text


def test_webhook_acknowledgment_histogram_counts_only_new_durable_intake(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    raw = b'{"id":42,"name":"#ACK","email":"ack@example.test"}'
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw),
        "X-Shopify-Webhook-Id": "synthetic-ack-histogram",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
    }

    def histogram():
        prefix = "popify_shopify_webhook_acknowledgment_seconds_"
        samples = {}
        for line in client.get("/metrics").text.splitlines():
            if line.startswith(prefix):
                key, value = line.removeprefix(prefix).rsplit(" ", 1)
                samples[key] = float(value)
        return samples

    before = histogram()
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 202
    accepted = histogram()
    assert accepted['bucket{le="+Inf"}'] == before['bucket{le="+Inf"}'] + 1
    assert accepted["count"] == before["count"] + 1
    assert accepted["sum"] > before["sum"]

    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 200
    invalid = {**headers, "X-Shopify-Hmac-SHA256": "invalid-signature"}
    assert client.post("/webhooks/shopify/orders", content=raw, headers=invalid).status_code == 401
    assert histogram() == accepted


def test_ready_reports_503_when_database_unavailable():
    class Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError("database down")

        def close(self):
            pass

    def broken_db():
        yield Broken()

    main.app.dependency_overrides[get_db] = broken_db
    try:
        response = client.get("/ready")
    finally:
        main.app.dependency_overrides[get_db] = override_db
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}


def test_metrics_never_exports_stored_data_even_when_seeded():
    from sqlalchemy import select

    from app.models import Approval, Case, Delivery, utcnow
    from tests.conftest import TestingSession

    with TestingSession() as db:
        db.add(
            Delivery(
                webhook_id="metrics-1",
                topic="orders/create",
                shop_domain="metrics.myshopify.com",
                payload={"id": "metrics-1"},
                status="received",
            )
        )
        db.add(
            Case(
                message="SENTINEL-CUSTOMER-MESSAGE",
                customer_email="sentinel@example.test",
                order_ref="#SENTINEL",
                category="order_status",
                confidence=80,
                draft="SENTINEL-DRAFT",
                status="queued",
                created_at=utcnow(),
            )
        )
        db.flush()
        case = db.scalar(select(Case).where(Case.message == "SENTINEL-CUSTOMER-MESSAGE"))
        db.add(
            Approval(
                kind="support",
                subject_type="case",
                subject_id=case.id,
                proposed_action="send_reply",
                revision=1,
                supporting_facts={"draft": "SENTINEL-DRAFT"},
                status="pending",
                created_at=utcnow(),
            )
        )
        db.commit()

    response = client.get("/metrics")
    assert response.status_code == 200
    body = response.text
    for sentinel in (
        "SENTINEL-CUSTOMER-MESSAGE",
        "sentinel@example.test",
        "SENTINEL-DRAFT",
        "#SENTINEL",
        "metrics-1",
        "metrics.myshopify.com",
    ):
        assert sentinel not in body
    for line in body.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            assert re.fullmatch(r"[-+]?\d+(\.\d+)?", value), line
    pending_line = next(
        line for line in body.splitlines() if line.startswith("popify_pending_approvals ")
    )
    assert pending_line.endswith(" 1.0")


def test_label_escaping_is_safe():
    assert _line("m", 1, {"k": 'a"b\\c'}) == 'm{k="a\\"b\\\\c"} 1'


def test_queue_metrics_distinguish_eligible_work_from_scheduled_retries():
    from datetime import timedelta

    from app.models import Case, Delivery, utcnow
    from tests.conftest import TestingSession

    now = utcnow()
    with TestingSession() as db:
        db.add(
            Delivery(
                webhook_id="old-due-delivery",
                topic="orders/create",
                shop_domain="metrics.myshopify.com",
                payload={"id": "synthetic"},
                status="received",
                received_at=now - timedelta(seconds=180),
            )
        )
        db.add(
            Case(
                message="Synthetic future retry",
                status="failed",
                created_at=now - timedelta(seconds=600),
                next_attempt_at=now + timedelta(seconds=600),
            )
        )
        db.commit()

    response = client.get("/metrics")
    assert response.status_code == 200
    body = response.text
    assert "popify_database_metrics_available 1" in body
    assert 'popify_queue_due_items{queue="orders"} 1.0' in body
    assert 'popify_queue_due_items{queue="support"} 0.0' in body
    assert 'popify_queue_oldest_due_seconds{queue="support"} 0.0' in body
    assert 'popify_queue_oldest_due_seconds{queue="actions"} 0.0' in body
    age = next(
        line
        for line in body.splitlines()
        if line.startswith('popify_queue_oldest_due_seconds{queue="orders"} ')
    )
    assert float(age.rsplit(" ", 1)[1]) >= 180


def test_metrics_report_query_failure_without_false_empty_queue(monkeypatch):
    def fail(_db):
        raise RuntimeError("synthetic database failure")

    monkeypatch.setattr("app.routes.health.render_database_metrics", fail)
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "popify_database_metrics_available 0" in response.text
    assert "commerceops_process_uptime_seconds" in response.text
    assert "popify_queue_oldest_due_seconds" not in response.text
    assert "synthetic database failure" not in response.text


def test_worker_and_recovery_metrics_reflect_persisted_state(monkeypatch):
    from datetime import timedelta

    from app.config import settings
    from app.models import Approval, Audit, Delivery, utcnow
    from tests.conftest import TestingSession

    monkeypatch.setattr(settings, "preview_mode", False)
    now = utcnow()
    with TestingSession() as db:
        for number, event, age in (
            (1, "poll_completed", 0),
            (2, "work_failed", 0),
            (3, "poll_completed", 240),
        ):
            db.add(
                Audit(
                    correlation_id="synthetic-metric",
                    entity_type="workflow",
                    entity_id=number,
                    event=event,
                    created_at=now - timedelta(seconds=age),
                )
            )
        db.add(
            Approval(
                kind="support",
                subject_type="case",
                subject_id=1,
                proposed_action="send_reply",
                status="approved",
                execution_status="ambiguous",
            )
        )
        db.add(
            Delivery(
                webhook_id="exhausted-metric",
                topic="orders/create",
                shop_domain="metrics.myshopify.com",
                payload={"id": "synthetic"},
                status="exhausted",
            )
        )
        db.commit()

    body = client.get("/metrics").text
    assert 'popify_worker_attention{workflow="1",state="stale"} 0.0' in body
    assert 'popify_worker_attention{workflow="1",state="failed"} 0.0' in body
    assert 'popify_worker_attention{workflow="2",state="failed"} 1.0' in body
    assert 'popify_worker_attention{workflow="2",state="stale"} 0.0' in body
    assert 'popify_worker_attention{workflow="3",state="stale"} 1.0' in body
    assert 'popify_recovery_attention_items{kind="uncertain_actions"} 1.0' in body
    assert 'popify_queue_exhausted_items{queue="orders"} 1.0' in body

    with TestingSession() as db:
        db.add(
            Audit(
                correlation_id="synthetic-recovered",
                entity_type="workflow",
                entity_id=2,
                event="poll_completed",
                created_at=now,
            )
        )
        db.commit()
    assert 'popify_worker_attention{workflow="2",state="failed"} 0.0' in client.get("/metrics").text

    monkeypatch.setattr(settings, "preview_mode", True)
    assert 'popify_worker_attention{workflow="3",state="stale"} 0.0' in client.get("/metrics").text


def test_worker_completion_metric_uses_latest_validated_observation(monkeypatch):
    from datetime import timedelta

    from app import operations
    from app.models import Audit, utcnow
    from tests.conftest import TestingSession

    now = utcnow()
    monkeypatch.setattr(operations, "utcnow", lambda: now)
    with TestingSession() as db:
        for timestamp in (now - timedelta(seconds=10), now + timedelta(hours=1)):
            db.add(
                Audit(
                    correlation_id="synthetic-worker-clock",
                    entity_type="workflow",
                    entity_id=1,
                    event="work_completed",
                    created_at=timestamp,
                )
            )
        db.commit()

    body = client.get("/metrics").text
    assert 'popify_worker_last_completed_timestamp_seconds{workflow="1"} 0.0' in body
    assert 'popify_worker_invalid_timestamp_items{workflow="1"} 1.0' in body
    with TestingSession() as db:
        db.add(
            Audit(
                correlation_id="synthetic-worker-clock",
                entity_type="workflow",
                entity_id=1,
                event="work_completed",
                created_at=now,
            )
        )
        db.commit()
    body = client.get("/metrics").text
    assert 'popify_worker_invalid_timestamp_items{workflow="1"} 0.0' in body
    assert (
        f'popify_worker_last_completed_timestamp_seconds{{workflow="1"}} {now.timestamp()}'
        in body
    )
