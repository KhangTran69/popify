import re

from app import main
from app.db import get_db
from app.observability import _line
from tests.conftest import client, override_db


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
    assert response.json() == {"detail": "database unavailable"}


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
