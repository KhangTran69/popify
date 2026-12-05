from datetime import timedelta

from app.models import Case, Delivery, utcnow
from app.services import process_delivery
from tests.workflows_common import TestingSession


def test_process_delivery_records_orders_queue_wait(monkeypatch):
    from app.services import intake

    seen = []
    monkeypatch.setattr(
        intake, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="queue-wait-orders",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            status="received",
            received_at=utcnow() - timedelta(seconds=90),
            payload={
                "id": 9901,
                "name": "#Q1",
                "email": "q@example.test",
                "updated_at": utcnow().isoformat(),
            },
        )
        db.add(delivery)
        db.commit()
        process_delivery(db, delivery.id)
    assert seen and seen[0][0] == "orders"
    assert 85 <= seen[0][1] <= 95


def test_process_support_records_support_queue_wait(monkeypatch):
    from app.services import support as support_services

    seen = []
    monkeypatch.setattr(
        support_services, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        case = Case(
            message="Where is my order?",
            status="queued",
            created_at=utcnow() - timedelta(seconds=90),
        )
        db.add(case)
        db.commit()
        monkeypatch.setattr(support_services, "create_support_case", lambda *args, **kwargs: case)
        support_services.process_support(db, case)
    assert seen and seen[0][0] == "support"
    assert 85 <= seen[0][1] <= 95


def test_retry_does_not_record_orders_queue_wait(monkeypatch):
    from app.services import intake

    seen = []
    monkeypatch.setattr(
        intake, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="queue-wait-retry",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            status="failed",
            attempts=1,
            received_at=utcnow() - timedelta(seconds=900),
            payload={
                "id": 9902,
                "name": "#Q2",
                "email": "q@example.test",
                "updated_at": utcnow().isoformat(),
            },
        )
        db.add(delivery)
        db.commit()
        process_delivery(db, delivery.id)
    assert seen == []


def test_retry_does_not_record_support_queue_wait(monkeypatch):
    from app.services import support as support_services

    seen = []
    monkeypatch.setattr(
        support_services, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        case = Case(
            message="Where is my order?",
            status="queued",
            attempts=1,
            created_at=utcnow() - timedelta(seconds=900),
        )
        db.add(case)
        db.commit()
        monkeypatch.setattr(support_services, "create_support_case", lambda *args, **kwargs: case)
        support_services.process_support(db, case)
    assert seen == []
