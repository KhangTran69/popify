import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db import Base
from app.models import Audit, Delivery, utcnow
from app.services import process_delivery
from scripts.verify_mixed_outage import inspect_orders


def test_mixed_outage_inspection_requires_unique_durable_processed_evidence():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            now = utcnow()
            delivery = Delivery(
                webhook_id="synthetic-mixed-outage",
                shop_domain="demo.myshopify.com",
                topic="orders/create",
                status="received",
                payload={
                    "id": "synthetic-mixed-outage",
                    "name": "#SYNTH-OUTAGE",
                    "created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                },
            )
            db.add(delivery)
            db.commit()
            assert inspect_orders(db, [delivery.webhook_id], pending=True) == []
            assert process_delivery(db, delivery.id)["status"] == "processed"
            assert len(inspect_orders(db, [delivery.webhook_id], pending=False)) == 1
            with pytest.raises(AssertionError):
                inspect_orders(db, [delivery.webhook_id], pending=True)
            processed = db.scalar(
                select(Audit).where(
                    Audit.entity_type == "delivery",
                    Audit.entity_id == delivery.id,
                    Audit.event == "delivery_processed",
                )
            )
            assert processed is not None
            db.add(
                Audit(
                    entity_type="delivery",
                    entity_id=delivery.id,
                    event="delivery_processed",
                    correlation_id="synthetic-duplicate-evidence",
                )
            )
            db.commit()
            with pytest.raises(AssertionError):
                inspect_orders(db, [delivery.webhook_id], pending=False)
    finally:
        engine.dispose()


def test_mixed_outage_inspection_refuses_missing_acknowledged_record():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db, pytest.raises(AssertionError, match="lost or duplicated"):
            inspect_orders(db, ["missing-synthetic"], pending=True)
    finally:
        engine.dispose()
