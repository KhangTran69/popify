import base64
import hashlib
import hmac
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main
from app.config import settings
from app.db import Base, get_db
from app.models import (
    Case,
    Order,
    utcnow,
)
from app.services import (
    create_approval as service_create_approval,
)
from app.services import (
    decide_approval,
    execute_approved,
)

engine = create_engine(
    "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
)
TestingSession = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(engine)


def create_approval(db, kind, subject_type, subject_id, action, facts, revision=None):
    """Give legacy service tests coherent source rows for freshness validation."""
    if subject_type == "order" and action == "review_delayed_order" and not db.get(Order, subject_id):
        order = Order(
            id=subject_id, shop_domain="test.myshopify.com", external_id=f"test-{subject_id}",
            order_number=f"#{subject_id}", email="test@example.test", currency="USD",
            total="12.00", fulfillment_status="unfulfilled", financial_status="paid",
            created_at=utcnow() - timedelta(hours=72), source_updated_at=utcnow(), payload={},
        )
        db.add(order)
        db.flush()
    if subject_type == "case" and not db.get(Case, subject_id):
        order = Order(
            shop_domain="test.myshopify.com", external_id=f"case-order-{subject_id}",
            order_number=f"#CASE-{subject_id}", email="test@example.test", currency="USD",
            total="12.00", fulfillment_status="unfulfilled", financial_status="paid",
            created_at=utcnow() - timedelta(hours=72), source_updated_at=utcnow(), payload={},
        )
        db.add(order)
        db.flush()
        category = facts.get("category", "other")
        db.add(Case(
            id=subject_id, order_id=order.id, order_ref=order.order_number,
            customer_email=order.email, message=facts.get("customer_message", "Synthetic inquiry"),
            category=category, confidence=facts.get("confidence", 80),
            draft=facts.get("draft", "Synthetic reviewed draft"), status="needs_review",
            missing_info=facts.get("missing_info", ""),
        ))
        db.flush()
    source_order = None
    if subject_type == "order":
        source_order = db.get(Order, subject_id)
    elif subject_type == "case":
        case = db.get(Case, subject_id)
        source_order = db.get(Order, case.order_id) if case and case.order_id else None
    if source_order:
        source_order.shop_domain = source_order.shop_domain or "test.myshopify.com"
        source_order.external_id = source_order.external_id or f"test-{source_order.id}"
        source_order.order_number = source_order.order_number or f"#TEST-{source_order.id}"
        source_order.email = source_order.email or "test@example.test"
        source_order.currency = source_order.currency or "USD"
        source_order.total = source_order.total or "12.00"
        source_order.fulfillment_status = source_order.fulfillment_status or "unfulfilled"
        source_order.financial_status = source_order.financial_status or "paid"
        source_order.created_at = source_order.created_at or (utcnow() - timedelta(hours=72))
        if action == "review_delayed_order" and source_order.created_at > utcnow() - timedelta(hours=settings.order_delay_hours + 1):
            source_order.created_at = utcnow() - timedelta(hours=settings.order_delay_hours + 2)
        source_order.source_updated_at = source_order.source_updated_at or utcnow()
        source_order.payload = source_order.payload or {}
        db.flush()
        completed = dict(facts)
        completed.setdefault("order_number", source_order.order_number)
        completed.setdefault("order_id", source_order.id)
        completed.setdefault("order_fulfillment_status", source_order.fulfillment_status)
        completed.setdefault("order_financial_status", source_order.financial_status)
        completed.setdefault("order_total", f"{source_order.currency} {source_order.total}")
        completed.setdefault("order_source_updated_at", source_order.source_updated_at.isoformat())
        completed.setdefault("created_at", source_order.created_at.isoformat())
        completed.setdefault("hours_threshold", settings.order_delay_hours)
        if subject_type == "case":
            case = db.get(Case, subject_id)
            completed.setdefault("customer_email", case.customer_email)
            completed.setdefault("case_order_ref", case.order_ref)
            completed.setdefault("order_email", source_order.email if case.order_id else None)
            completed.setdefault("customer_message", case.message)
            completed.setdefault("policy", settings.store_policies[case.category])
            completed.setdefault("category", case.category)
            completed.setdefault("confidence", case.confidence)
            completed.setdefault("draft", case.draft)
            completed.setdefault("missing_info", case.missing_info or "")
            completed.setdefault("case_status", case.status)
        facts = completed
    return service_create_approval(db, kind, subject_type, subject_id, action, facts, revision)


def override_db():
    db = TestingSession()
    try:
        yield db
    finally:
        db.close()

main.app.dependency_overrides[get_db] = override_db
client = TestClient(main.app)


def run_due(db, approval):
    approval.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.flush()
    execute_approved(db, approval)
    db.commit()


def sig(raw, secret="test-secret"):
    return base64.b64encode(
        hmac.new(secret.encode(), raw, hashlib.sha256).digest()
    ).decode()


def make_ambiguous_approval(subject_id):
    with TestingSession() as db:
        approval = create_approval(
            db, "support", "case", subject_id, "send_reply",
            {"draft": "Reviewed synthetic reply", "category": "order_status", "confidence": 80},
        )
        decide_approval(db, approval.id, "approved", "operator")
        execute_approved(db, approval, mock_outcome="ambiguous")
        db.commit()
        return approval.id


def sign_in():
    import re

    token = re.search(
        r'name="csrf_token" value="([^"]+)', client.get("/login").text
    ).group(1)
    result = client.post(
        "/login",
        data={
            "username": settings.operator_username,
            "password": settings.operator_password,
            "csrf_token": token,
        },
    )
    assert result.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)', result.text).group(1)


@pytest.fixture(autouse=True)
def clean_database():
    """Fresh tables and session cookies for every workflows test."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    client.cookies.clear()
    yield
