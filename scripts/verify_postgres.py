"""Exercise concurrent behavior in an isolated, temporary PostgreSQL schema."""

import base64
import hashlib
import hmac
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app import main, services
from app.action_provider import ActionResult
from app.config import settings
from app.db import Base, engine, get_db
from app.identity import manage_account, managed_login, session_account
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    Order,
    utcnow,
)
from app.preview_scenarios import (
    latest_reconciliations,
    related_approval_ids,
    unresolved_related_approvals,
)
from app.recovery import recovery_counts, recovery_page
from app.routes.integrations import scan_delayed
from app.services import (
    SupportRequestKeyConflict,
    approval_freshness_differences,
    create_approval,
    decide_approval,
    execute_approved,
    process_delivery,
    queue_approval_retry,
    queue_support,
    reconcile_approval_execution,
    refresh_approval,
)
from app.services import execution as execution_service
from app.services.approvals import pending_order_link_candidate
from app.services.execution import ATTEMPT_CHECKPOINT
from app.workers import process_next_delivery, scan_delayed_orders
from scripts.check_operations import check_wal_archiver, configure_monitor_transaction
from scripts.single_store_review import inspect_scope


def measure_workflow_index(isolated):
    """Compare actual plans on synthetic rows in the verifier-owned schema only."""
    query = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT id FROM audit_events WHERE entity_type='workflow' AND entity_id=999 AND event='work_completed' ORDER BY id DESC LIMIT 1"
    with isolated.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO audit_events (correlation_id, entity_type, entity_id, event, actor, details, created_at) VALUES ('synthetic-index-check','workflow',999,'work_completed','system','{}',now())"
        )
        conn.exec_driver_sql(
            "INSERT INTO audit_events (correlation_id, entity_type, entity_id, event, actor, details, created_at) SELECT 'synthetic-index-check','case',i,'inquiry_queued','system','{}',now() FROM generate_series(1, 30000) AS i"
        )
        conn.exec_driver_sql("ANALYZE audit_events")
        conn.exec_driver_sql("DROP INDEX ix_audit_workflow_recent")

        def sample():
            conn.exec_driver_sql(query).scalar_one()
            rows = [conn.exec_driver_sql(query).scalar_one()[0] for _ in range(3)]
            return {
                "execution_ms": [row["Execution Time"] for row in rows],
                "plan": rows[-1]["Plan"],
            }

        before = sample()
        conn.exec_driver_sql(
            "CREATE INDEX ix_audit_workflow_recent ON audit_events(entity_type, entity_id, event, id)"
        )
        conn.exec_driver_sql("ANALYZE audit_events")
        after = sample()
        print(
            "WORKFLOW INDEX BENCHMARK "
            + json.dumps(
                {
                    "synthetic_rows": 30000,
                    "without_index_ms": before["execution_ms"],
                    "with_index_ms": after["execution_ms"],
                    "without_index_plan": before["plan"],
                    "with_index_plan": after["plan"],
                }
            )
        )


def verify_intake_contention(sessions, raw, headers):
    """Hold real relation locks; verify bounded HTTP failure and durable retry."""
    sqlstates = []
    previous_override = main.app.dependency_overrides[get_db]

    def bounded_session_override():
        with sessions() as db:
            # Test-only backstop: a regression cannot leave CI waiting indefinitely.
            db.execute(text("SET LOCAL statement_timeout = '10s'"))
            try:
                yield db
            except DBAPIError as exc:
                sqlstates.append(getattr(exc.orig, "sqlstate", None))
                raise

    delivery_headers = {**headers, "X-Shopify-Webhook-Id": "intake-lock-probe"}
    support_payload = {
        "message": "Synthetic intake contention probe",
        "request_key": "intake-lock-probe",
    }
    support_headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    probes = (
        (
            "deliveries",
            "/webhooks/shopify/orders",
            {"content": raw, "headers": delivery_headers},
            Delivery,
            Delivery.webhook_id,
            200,
        ),
        (
            "support_cases",
            "/api/support",
            {"json": support_payload, "headers": support_headers},
            Case,
            Case.request_key,
            202,
        ),
    )
    main.app.dependency_overrides[get_db] = bounded_session_override
    try:
        with TestClient(main.app) as client:
            for table, path, kwargs, model, key, replay_status in probes:
                with sessions() as holder:
                    holder.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
                    response = client.post(path, **kwargs)
                    assert response.status_code == 503, response.status_code
                    assert response.headers.get("Retry-After") == "5"
                    assert "Database temporarily unavailable" in response.json()["detail"]
                    assert sqlstates[-1:] == ["55P03"], sqlstates
                    holder.rollback()
                with sessions() as db:
                    assert (
                        db.scalar(
                            select(func.count())
                            .select_from(model)
                            .where(key == "intake-lock-probe")
                        )
                        == 0
                    )
                assert client.post(path, **kwargs).status_code == 202
                assert client.post(path, **kwargs).status_code == replay_status
                with sessions() as db:
                    assert (
                        db.scalar(
                            select(func.count())
                            .select_from(model)
                            .where(key == "intake-lock-probe")
                        )
                        == 1
                    )
        assert sqlstates == ["55P03", "55P03"], sqlstates
    finally:
        main.app.dependency_overrides[get_db] = previous_override
    print("PASS: signed intake without event ID and support intake recover from bounded locks")


def verify_equal_timestamp_conflict(sessions):
    """Competing same-instant receipts preserve one order and the losing evidence."""
    identity = "tied-" + uuid.uuid4().hex
    delivery_ids = []
    with sessions() as db:
        for amount in ("10.00", "20.00"):
            delivery = Delivery(
                webhook_id=identity + amount,
                topic="orders/updated",
                shop_domain="demo.myshopify.com",
                payload={
                    "id": identity,
                    "total_price": amount,
                    "updated_at": "2026-01-01T00:00:00Z",
                },
            )
            db.add(delivery)
            db.flush()
            delivery_ids.append(delivery.id)
        db.commit()

    def process(delivery_id):
        with sessions() as db:
            return process_delivery(db, delivery_id)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(process, delivery_ids)) == ["processed", "processed"]
    with sessions() as db:
        order = db.scalar(select(Order).where(Order.external_id == identity))
        assert order.total in ("10.00", "20.00")
        deliveries = list(db.scalars(select(Delivery).where(Delivery.id.in_(delivery_ids))))
        losing = next(row for row in deliveries if row.payload["total_price"] != order.total)
        events = list(
            db.scalars(
                select(Audit).where(
                    Audit.event == "source_timestamp_conflict",
                    Audit.correlation_id == losing.webhook_id,
                )
            )
        )
        assert {(item.entity_type, item.entity_id) for item in events} == {
            ("order", order.id),
            ("delivery", losing.id),
        }
        assert all(item.details == {"differing_fields": ["total"]} for item in events)
        assert all(row.status == "processed" and row.attempts == 1 for row in deliveries)
    print(
        "PASS: competing equal-timestamp receipts preserve the winning facts and conflict evidence"
    )


def verify_partial_order_updates(sessions):
    """Competing sparse receipts cannot reset previously saved unrelated facts."""
    identity = "partial-" + uuid.uuid4().hex
    with sessions() as db:
        original = Delivery(
            webhook_id=identity + "-initial",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={
                "id": identity,
                "name": "#PARTIAL",
                "email": "synthetic@example.test",
                "currency": "PHP",
                "total_price": "1200.00",
                "financial_status": "paid",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            },
        )
        db.add(original)
        db.commit()
        assert process_delivery(db, original.id)["status"] == "processed"
        ids = []
        for day in (2, 3, 4):
            row = Delivery(
                webhook_id=f"{identity}-{day}",
                topic="orders/updated",
                shop_domain="demo.myshopify.com",
                payload={
                    "id": identity,
                    "updated_at": f"2026-01-0{day}T00:00:00Z",
                    "fulfillment_status": "fulfilled" if day == 4 else "unfulfilled",
                },
            )
            db.add(row)
            db.flush()
            ids.append(row.id)
        db.commit()

    def process(delivery_id):
        with sessions() as db:
            return process_delivery(db, delivery_id)["status"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(process, ids)) == ["processed"] * 3
    with sessions() as db:
        order = db.scalar(select(Order).where(Order.external_id == identity))
        assert order.source_updated_at.date().isoformat() == "2026-01-04"
        assert order.fulfillment_status == "fulfilled"
        assert order.order_number == "#PARTIAL" and order.email == "synthetic@example.test"
        assert order.currency == "PHP" and order.total == "1200.00"
        assert order.financial_status == "paid"
        assert order.created_at.date().isoformat() == "2026-01-01"
        assert all(db.get(Delivery, key).attempts == 1 for key in ids)
    print("PASS: competing sparse Shopify receipts preserve unrelated order facts")


def verify_late_order_link(sessions):
    """Concurrent explicit first-link requests produce one pending replacement."""
    key = "late-order-" + uuid.uuid4().hex
    with sessions() as db:
        case = services.create_support_case(db, "Where is my order?", key, "late@example.test")
        approval = db.scalar(
            select(Approval).where(Approval.subject_type == "case", Approval.subject_id == case.id)
        )
        approval_id = approval.id
        db.add(
            Order(
                external_id=key,
                order_number=key,
                email="late@example.test",
                shop_domain="demo.myshopify.com",
                total="16.00",
            )
        )
        db.commit()
        candidate = pending_order_link_candidate(db, approval)
        assert candidate is not None
        observed = candidate[1]

    def refresh(_index):
        with sessions() as db:
            return refresh_approval(
                db, approval_id, "test-reviewer", observed_order_link=observed
            ).id

    with ThreadPoolExecutor(max_workers=4) as pool:
        replacements = list(pool.map(refresh, range(4)))
    assert len(set(replacements)) == 1
    with sessions() as db:
        old = db.get(Approval, approval_id)
        new = db.get(Approval, replacements[0])
        assert old.status == "superseded" and old.supporting_facts["order_id"] is None
        assert new.status == "pending" and new.attempts == 0
        assert db.get(Case, old.subject_id).order_id == new.supporting_facts["order_id"]
        assert (
            db.scalar(
                select(func.count())
                .select_from(Audit)
                .where(
                    Audit.entity_type == "case",
                    Audit.entity_id == old.subject_id,
                    Audit.event == "support_order_link_confirmed",
                )
            )
            == 1
        )
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key.in_(
                        [f"approval:{approval_id}", f"approval:{new.id}"]
                    )
                )
            )
            is None
        )
    print("PASS: concurrent explicit first order link creates one pending replacement")


def verify_selected_store_scope(sessions):
    """Verify queue claims and delayed scans on an actual isolated PostgreSQL schema."""
    previous = settings.shopify_store_domain
    selected = "selected-scope.myshopify.com"
    foreign = "previous-scope.myshopify.com"
    old_time = utcnow() - timedelta(hours=settings.order_delay_hours + 1)
    try:
        settings.shopify_store_domain = selected
        with sessions() as db:
            old = Delivery(
                webhook_id="scope-old-receipt",
                topic="orders/create",
                shop_domain=foreign,
                payload={"id": "scope-old", "created_at": old_time.isoformat()},
            )
            current = Delivery(
                webhook_id="scope-current-receipt",
                topic="orders/create",
                shop_domain=selected,
                payload={"id": "scope-current", "created_at": old_time.isoformat()},
            )
            db.add_all([old, current])
            db.commit()
            old_id = old.id
            assert process_delivery(db, old_id)["status"] == "scope_blocked"
            assert process_next_delivery(db)["status"] == "processed"
            assert process_next_delivery(db)["status"] == "idle"
            db.refresh(old)
            db.refresh(current)
            assert old.status == "received" and old.attempts == 0
            assert current.status == "processed"
            foreign_receipt_order = db.scalar(
                select(Order.id).where(
                    Order.shop_domain == foreign, Order.external_id == "scope-old"
                )
            )
            assert foreign_receipt_order is None
            foreign_order = Order(
                shop_domain=foreign,
                external_id="scope-foreign-delayed",
                order_number="#SCOPE-FOREIGN",
                created_at=old_time,
            )
            db.add(foreign_order)
            db.commit()
            foreign_order_id = foreign_order.id
            selected_order_id = db.scalar(
                select(Order.id).where(
                    Order.shop_domain == selected, Order.external_id == "scope-current"
                )
            )
            assert selected_order_id is not None
            assert scan_delayed_orders(db) == (1, 1, False)
            selected_approval = db.scalar(
                select(Approval.id).where(
                    Approval.subject_type == "order",
                    Approval.subject_id == selected_order_id,
                    Approval.proposed_action == "review_delayed_order",
                )
            )
            assert selected_approval is not None
            foreign_approval = db.scalar(
                select(Approval.id).where(
                    Approval.subject_type == "order", Approval.subject_id == foreign_order_id
                )
            )
            assert foreign_approval is None
        with sessions() as monitor:
            configure_monitor_transaction(monitor)
            review = inspect_scope(monitor)
            assert review["status"] == "attention"
            assert review["counts"]["orders_outside_selected_store"] >= 1
            assert review["counts"]["deliveries_outside_selected_store"] >= 1
            assert review["tenant_isolation"] == "not_evaluated"
            assert foreign not in json.dumps(review)
        print("PASS: PostgreSQL selected-store claims, delayed scan, and aggregate review.")
    finally:
        settings.shopify_store_domain = previous


def verify_cached_receipt_state(sessions):
    """Exercise independent transactions with deliberately retained ORM identities."""
    previous = settings.shopify_store_domain
    shop = "cached-state-scope.myshopify.com"
    try:
        settings.shopify_store_domain = shop
        with sessions() as db:

            def receipt(key, timestamp, total):
                return Delivery(
                    webhook_id=f"cached-state-{key}",
                    topic="orders/create",
                    shop_domain=shop,
                    payload={
                        "id": "cached-state-order",
                        "created_at": "2026-01-01T00:00:00Z",
                        "updated_at": timestamp,
                        "total_price": total,
                    },
                )

            first = receipt("first", "2026-01-01T00:00:00Z", "10.00")
            middle = receipt("middle", "2026-01-02T00:00:00Z", "20.00")
            latest = receipt("latest", "2026-01-03T00:00:00Z", "30.00")
            foreign = receipt("foreign", "2026-01-04T00:00:00Z", "40.00")
            db.add_all([first, middle, latest, foreign])
            db.commit()
            middle_id, latest_id, foreign_id = middle.id, latest.id, foreign.id
            result = process_delivery(db, first.id)
            assert result["status"] == "processed"
            order_id = result["order_id"]

        with sessions() as stale:
            cached_order = stale.get(Order, order_id)
            cached_latest = stale.get(Delivery, latest_id)
            cached_foreign = stale.get(Delivery, foreign_id)
            assert cached_order.total == "10.00"
            assert cached_latest.status == "received"
            stale.commit()
            with sessions() as writer:
                assert process_delivery(writer, latest_id)["status"] == "processed"
                changed = writer.get(Delivery, foreign_id)
                changed.shop_domain = "cached-state-foreign.myshopify.com"
                writer.commit()

            # No stale cached delivery may consume another attempt or undo a later update.
            assert process_delivery(stale, latest_id)["status"] == "duplicate"
            assert cached_latest.status == "processed" and cached_latest.attempts == 1
            assert process_delivery(stale, middle_id)["status"] == "processed"
            assert cached_order.total == "30.00"
            assert process_delivery(stale, foreign_id)["status"] == "scope_blocked"
            assert cached_foreign.attempts == 0
            stale.commit()

        with sessions() as db:
            assert db.get(Order, order_id).total == "30.00"
            assert db.get(Delivery, latest_id).attempts == 1
            assert db.get(Delivery, foreign_id).status == "received"
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(Audit)
                    .where(
                        Audit.entity_type == "delivery",
                        Audit.entity_id == latest_id,
                        Audit.event == "delivery_processed",
                    )
                )
                == 1
            )
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(Audit)
                    .where(
                        Audit.entity_type == "order",
                        Audit.entity_id == order_id,
                        Audit.event == "stale_event_ignored",
                    )
                )
                == 1
            )
        print("PASS: cached receipt identity, newer order facts and selected-store lock rechecks")
    finally:
        settings.shopify_store_domain = previous


def verify_observation_contention(isolated, sessions):
    """A held relation must produce unavailable observations, then recover."""
    sqlstates = []
    previous_override = main.app.dependency_overrides[get_db]

    def bounded_session_override():
        with sessions() as db:
            db.execute(text("SET LOCAL statement_timeout = '10s'"))
            yield db

    def record_error(context):
        sqlstates.append(getattr(context.original_exception, "sqlstate", None))

    main.app.dependency_overrides[get_db] = bounded_session_override
    event.listen(isolated, "handle_error", record_error)
    try:
        with TestClient(main.app) as client:
            with sessions() as holder:
                holder.execute(text("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE"))
                response = client.get("/ready")
                assert response.status_code == 503
                assert response.json() == {"status": "not_ready"}
                assert sqlstates == ["55P03"], sqlstates
                assert client.get("/live").status_code == 200
                holder.rollback()
            assert client.get("/ready").json() == {"status": "ready"}

            with sessions() as holder:
                holder.execute(text("LOCK TABLE approvals IN ACCESS EXCLUSIVE MODE"))
                response = client.get("/metrics")
                assert response.status_code == 200
                assert "popify_database_metrics_available 0" in response.text
                assert "commerceops_process_uptime_seconds" in response.text
                assert "popify_queue_oldest_due_seconds" not in response.text
                assert sqlstates == ["55P03", "55P03"], sqlstates
                holder.rollback()
            recovered = client.get("/metrics")
            assert recovered.status_code == 200
            assert "popify_database_metrics_available 1" in recovered.text
            assert "popify_queue_oldest_due_seconds" in recovered.text
    finally:
        event.remove(isolated, "handle_error", record_error)
        main.app.dependency_overrides[get_db] = previous_override
    print("PASS: bounded readiness and metrics queries recover after actual PostgreSQL contention")


def run():
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Run inside the Compose API container")
    schema = "verify_" + uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))
    isolated = create_engine(
        settings.database_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = sessionmaker(isolated, expire_on_commit=False)
    old_secret = settings.shopify_webhook_secret
    try:
        Base.metadata.create_all(isolated)
        # Actual PostgreSQL snapshot sees a consistent committed version even
        # when another session commits during a poll.
        with sessions() as monitor:
            configure_monitor_transaction(monitor)
            assert monitor.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            assert monitor.scalar(text("SHOW transaction_read_only")) == "on"
            assert monitor.scalar(text("SHOW statement_timeout")) == "5s"
            assert monitor.scalar(text("SHOW lock_timeout")) == "2s"
            archive_status = {"status": "healthy", "alerts": []}
            check_wal_archiver(monitor, archive_status, 900)
            # This verifier uses a dedicated PostgreSQL service with archiving off.
            if monitor.scalar(text("SHOW archive_mode")) == "off":
                assert archive_status["alerts"][0]["code"] == "wal_archive_unavailable"
            print("PASS: actual read-only PostgreSQL WAL archive status query")
            assert monitor.scalar(select(func.count(Delivery.id))) == 0
            with sessions() as writer:
                writer.add(
                    Delivery(
                        webhook_id="monitor-snapshot-probe",
                        topic="orders/create",
                        shop_domain="demo.myshopify.com",
                        payload={},
                    )
                )
                writer.commit()
            assert monitor.scalar(select(func.count(Delivery.id))) == 0
            try:
                monitor.execute(text("DELETE FROM deliveries"))
                raise AssertionError("Read-only monitor transaction allowed a mutation")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "25006"
                monitor.rollback()
        with sessions() as monitor:
            configure_monitor_transaction(monitor)
            assert monitor.scalar(select(func.count(Delivery.id))) == 1
        # Test real relation lock contention against the monitor's bounded wait.
        with sessions() as holder, sessions() as monitor:
            holder.execute(text("LOCK TABLE deliveries IN ACCESS EXCLUSIVE MODE"))
            configure_monitor_transaction(monitor)
            try:
                monitor.scalar(select(func.count(Delivery.id)))
                raise AssertionError("Monitor unexpectedly acquired held table lock")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03"
                monitor.rollback()
            holder.rollback()
        with sessions() as cleanup:
            cleanup.execute(
                text("DELETE FROM deliveries WHERE webhook_id='monitor-snapshot-probe'")
            )
            cleanup.commit()
        print(
            "PASS: read-only repeatable monitor snapshot and bounded PostgreSQL relation lock timeout"
        )
        # Hold a real PostgreSQL relation lock on a table used by workflow 03.
        # Its bounded failure must be committed to the independent audit table.
        with sessions() as holder, sessions() as worker:
            holder.execute(text("LOCK TABLE approvals IN ACCESS EXCLUSIVE MODE"))
            try:
                scan_delayed([settings.n8n_webhook_secret], worker)
                raise AssertionError("Exception worker unexpectedly acquired held table lock")
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03"
            with sessions() as observer:
                event = observer.scalar(
                    select(Audit)
                    .where(Audit.entity_type == "workflow", Audit.entity_id == 3)
                    .order_by(Audit.id.desc())
                    .limit(1)
                )
                assert event.event == "work_failed"
                assert event.details == {
                    "status": "unavailable",
                    "reason": "database_lock_timeout",
                }
            holder.rollback()
            scan_delayed([settings.n8n_webhook_secret], worker)
            event = worker.scalar(
                select(Audit)
                .where(Audit.entity_type == "workflow", Audit.entity_id == 3)
                .order_by(Audit.id.desc())
                .limit(1)
            )
            assert event.event == "poll_completed"
        print("PASS: actual exception worker lock timeout and subsequent scheduled poll")
        with sessions() as db:
            manage_account(
                db,
                "concurrency-user",
                "create",
                role="reviewer",
                password="synthetic-test-password",
            )

        def fail_login(index):
            with sessions() as db:
                return managed_login(db, "concurrency-user", "wrong", f"synthetic-{index}")[2]

        with ThreadPoolExecutor(max_workers=6) as pool:
            waits = list(pool.map(fail_login, range(6)))
        assert sum(wait > 0 for wait in waits) == 1, waits
        with sessions() as db:
            manage_account(
                db, "revocable-user", "create", role="support", password="synthetic-test-password"
            )
            _, token, _ = managed_login(
                db, "revocable-user", "synthetic-test-password", "synthetic-valid"
            )
            assert session_account(db, token) is not None
            manage_account(db, "revocable-user", "revoke")
        with sessions() as db:
            assert session_account(db, token) is None
        print("PASS: concurrent managed login budget and cross-session revocation")

        def session_override():
            with sessions() as db:
                yield db

        main.app.dependency_overrides[get_db] = session_override
        settings.shopify_webhook_secret = "isolated-test-secret"
        raw = json.dumps(
            {
                "id": "concurrent",
                "name": "#CONCURRENT",
                "updated_at": utcnow().isoformat(),
            }
        ).encode()
        headers = {
            "X-Shopify-Hmac-SHA256": base64.b64encode(
                hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
            ).decode(),
            "X-Shopify-Webhook-Id": "same-delivery",
            "X-Shopify-Shop-Domain": settings.shopify_store_domain or "demo.myshopify.com",
        }

        def receive(_):
            with TestClient(main.app) as client:
                return client.post(
                    "/webhooks/shopify/orders", content=raw, headers=headers
                ).status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(receive, range(6)))
        assert statuses.count(202) == 1 and statuses.count(200) == 5, statuses
        with sessions() as db:
            assert db.scalar(select(func.count(Delivery.id))) == 1
            delivery_id = db.scalar(select(Delivery.id))

        changed = json.dumps({**json.loads(raw), "name": "#CONFLICT"}).encode()
        changed_headers = {
            **headers,
            "X-Shopify-Hmac-SHA256": base64.b64encode(
                hmac.new(settings.shopify_webhook_secret.encode(), changed, hashlib.sha256).digest()
            ).decode(),
        }
        with TestClient(main.app) as client:
            assert (
                client.post(
                    "/webhooks/shopify/orders", content=changed, headers=changed_headers
                ).status_code
                == 409
            )
        with sessions() as db:
            assert db.get(Delivery, delivery_id).payload["name"] == "#CONCURRENT"
        print("PASS: conflicting signed delivery ID rejected without replacing original evidence")

        def process(_):
            with sessions() as db:
                return process_delivery(db, delivery_id)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(process, range(6)))
        with sessions() as db:
            assert db.scalar(select(func.count(Order.id))) == 1
            now = utcnow()
            ids = []
            for i in range(6):
                d = Delivery(
                    webhook_id=f"ordered-{i}",
                    topic="orders/updated",
                    shop_domain="demo.myshopify.com",
                    payload={
                        "id": "first-insert-race",
                        "name": "#RACE",
                        "updated_at": (now + timedelta(seconds=i)).isoformat(),
                        "total_price": str(i),
                    },
                )
                db.add(d)
                db.flush()
                ids.append(d.id)
            db.commit()

        def process_id(delivery):
            with sessions() as db:
                return process_delivery(db, delivery)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(process_id, ids[::-1]))
        with sessions() as db:
            row = db.scalar(select(Order).where(Order.external_id == "first-insert-race"))
            assert row.total == "5"

        def submit_support(message):
            with sessions() as db:
                try:
                    case = queue_support(
                        db,
                        message,
                        "#CONFLICT",
                        "conflict@example.test",
                        "same-support-key",
                    )
                    return ("queued", case.id)
                except SupportRequestKeyConflict:
                    return ("conflict", None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            support_results = list(
                pool.map(submit_support, ["Where is my order?", "Refund this order."])
            )
        assert sorted(result[0] for result in support_results) == [
            "conflict",
            "queued",
        ], support_results
        with sessions() as db:
            assert (
                db.scalar(select(func.count(Case.id)).where(Case.request_key == "same-support-key"))
                == 1
            )
            # Approval decisions validate current order state and delay eligibility.
            delayed_order = db.get(Order, row.id)
            delayed_order.created_at = utcnow() - timedelta(hours=settings.order_delay_hours + 1)
            delayed_order.fulfillment_status = "unfulfilled"
            db.flush()
            a = create_approval(
                db,
                "exception",
                "order",
                delayed_order.id,
                "review_delayed_order",
                {
                    "order_number": delayed_order.order_number,
                    "order_id": delayed_order.id,
                    "hours_threshold": settings.order_delay_hours,
                    "created_at": delayed_order.created_at.isoformat(),
                    "order_fulfillment_status": delayed_order.fulfillment_status,
                    "order_financial_status": delayed_order.financial_status,
                    "order_total": f"{delayed_order.currency} {delayed_order.total}",
                    "order_source_updated_at": delayed_order.source_updated_at.isoformat(),
                },
            )
            differences = approval_freshness_differences(db, a)
            assert not differences, f"PostgreSQL approval fixture is stale: {differences}"
            db.commit()
            aid = a.id

        def approve(_):
            with sessions() as db:
                decide_approval(db, aid, "approved", "test-operator")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(approve, range(6)))
        with sessions() as db:
            assert db.scalar(select(func.count(ActionExecution.id))) == 0

        # Conflicting operator clicks serialize on the subject lifecycle; only
        # the first committed decision is authoritative.
        with sessions() as db:
            conflict_order = Order(
                shop_domain="demo.myshopify.com",
                external_id="decision-conflict",
                order_number="#DECISION-RACE",
                email="race@example.test",
                currency="USD",
                total="20.00",
                fulfillment_status="unfulfilled",
                financial_status="paid",
                created_at=utcnow() - timedelta(hours=settings.order_delay_hours + 2),
                source_updated_at=utcnow(),
                payload={},
            )
            db.add(conflict_order)
            db.flush()
            conflict = create_approval(
                db,
                "exception",
                "order",
                conflict_order.id,
                "review_delayed_order",
                {
                    "order_number": conflict_order.order_number,
                    "order_id": conflict_order.id,
                    "hours_threshold": settings.order_delay_hours,
                    "created_at": conflict_order.created_at.isoformat(),
                    "order_fulfillment_status": conflict_order.fulfillment_status,
                    "order_financial_status": conflict_order.financial_status,
                    "order_total": "USD 20.00",
                    "order_source_updated_at": conflict_order.source_updated_at.isoformat(),
                },
            )
            db.commit()
            conflict_id = conflict.id

        def conflicting_decision(decision):
            with sessions() as db:
                return decide_approval(db, conflict_id, decision, decision).status

        with ThreadPoolExecutor(max_workers=2) as pool:
            decision_results = list(pool.map(conflicting_decision, ["approved", "rejected"]))
        assert len(set(decision_results)) == 1, decision_results
        with sessions() as db:
            decided = db.get(Approval, conflict_id)
            assert decided.status in ("approved", "rejected") and decided.actor == decided.status

        # A stale approval can be refreshed while an already selected worker
        # candidate runs. Both operations acquire the subject lock first.
        with sessions() as db:
            case = Case(
                message="Please check my order",
                category="order_status",
                confidence=82,
                draft="Reviewed support draft",
                status="needs_review",
                correlation_id="refresh-execute-race",
            )
            db.add(case)
            db.flush()
            facts = {
                "order_number": None,
                "order_id": None,
                "customer_email": None,
                "case_order_ref": None,
                "order_email": None,
                "customer_message": case.message,
                "policy": settings.store_policies[case.category],
                "order_fulfillment_status": None,
                "order_financial_status": None,
                "order_total": None,
                "order_source_updated_at": None,
                "category": case.category,
                "confidence": case.confidence,
                "draft": case.draft,
                "missing_info": "Verified order reference",
                "case_status": case.status,
                "correlation_id": case.correlation_id,
            }
            stale = create_approval(db, "support", "case", case.id, "send_reply", facts)
            stale.status = "approved"
            stale.execution_status = "evidence_changed"
            case.draft = "Current source draft"
            db.commit()
            stale_id = stale.id

        def refresh_stale(_):
            with sessions() as db:
                return refresh_approval(db, stale_id, "test-operator").id

        def execute_stale(_):
            with sessions() as db:
                approval = db.get(Approval, stale_id)
                execute_approved(db, approval)
                db.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            refresh_future = pool.submit(refresh_stale, 0)
            execute_future = pool.submit(execute_stale, 0)
            replacement_id = refresh_future.result(timeout=10)
            execute_future.result(timeout=10)
        with sessions() as db:
            assert db.get(Approval, stale_id).replacement_approval_id == replacement_id
            assert (
                db.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{stale_id}"
                    )
                )
                is None
            )

        # Competing manual requeue and worker execution must produce at most one
        # additional persisted attempt, with the existing backoff still applied.
        prior_failures = settings.mock_action_failures
        prior_ambiguous = settings.mock_action_ambiguous
        settings.mock_action_failures = 0
        settings.mock_action_ambiguous = False
        with sessions() as db:
            case = Case(
                message="Please check my order",
                category="order_status",
                confidence=82,
                draft="Retryable support draft",
                status="needs_review",
                missing_info="Verified order reference",
                correlation_id="retry-execute-race",
            )
            db.add(case)
            db.flush()
            facts = {
                "order_number": None,
                "order_id": None,
                "customer_email": None,
                "case_order_ref": None,
                "order_email": None,
                "customer_message": case.message,
                "policy": settings.store_policies[case.category],
                "order_fulfillment_status": None,
                "order_financial_status": None,
                "order_total": None,
                "order_source_updated_at": None,
                "category": case.category,
                "confidence": case.confidence,
                "draft": case.draft,
                "missing_info": "Verified order reference",
                "case_status": case.status,
                "correlation_id": case.correlation_id,
            }
            retryable = create_approval(db, "support", "case", case.id, "send_reply", facts)
            retryable.status = "approved"
            retryable.execution_status = "retryable"
            retryable.attempts = 1
            retryable.next_attempt_at = utcnow() - timedelta(seconds=1)
            db.add(
                ActionExecution(
                    idempotency_key=f"approval:{retryable.id}",
                    proposed_action=retryable.proposed_action,
                    evidence_hash=retryable.evidence_hash,
                    state="retryable",
                    attempts=1,
                )
            )
            db.commit()
            retry_id = retryable.id

        def requeue_and_run(_):
            with sessions() as db:
                try:
                    queue_approval_retry(db, retry_id, "test-operator")
                except ValueError:
                    db.rollback()  # execution won the lifecycle lock

        def execute_retry(_):
            with sessions() as db:
                execute_approved(db, db.get(Approval, retry_id))
                db.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(requeue_and_run, 0), pool.submit(execute_retry, 0)]
            for future in futures:
                future.result(timeout=10)
        settings.mock_action_failures = prior_failures
        settings.mock_action_ambiguous = prior_ambiguous
        with sessions() as db:
            retry_execution = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{retry_id}"
                )
            )
            assert retry_execution.state == "succeeded" and retry_execution.attempts == 2, {
                "execution_state": retry_execution.state,
                "execution_attempts": retry_execution.attempts,
                "approval_state": db.get(Approval, retry_id).execution_status,
                "approval_attempts": db.get(Approval, retry_id).attempts,
                "retry_deadline": db.get(Approval, retry_id).next_attempt_at,
                "freshness_differences": approval_freshness_differences(
                    db, db.get(Approval, retry_id)
                ),
            }

        # Hold the execution transaction immediately after it reads its locked
        # evidence. A concurrent order update must wait until the mock action
        # commits, then the next attempt must see that update as stale.
        freshness_checked = Event()
        release_execution = Event()
        source_update_started = Event()
        source_update_finished = Event()
        original_freshness = services.approval_freshness_differences

        def pause_after_freshness(db, approval):
            result = original_freshness(db, approval)
            if approval.id == aid:
                freshness_checked.set()
                if not release_execution.wait(10):
                    raise TimeoutError(
                        "concurrency verifier timed out waiting to release execution"
                    )
            return result

        services.approval_freshness_differences = pause_after_freshness

        def execute_once():
            with sessions() as db:
                execute_approved(db, db.get(Approval, aid))
                db.commit()

        def update_order():
            source_update_started.set()
            with sessions() as db:
                locked_order = db.scalar(select(Order).where(Order.id == row.id).with_for_update())
                locked_order.fulfillment_status = "fulfilled"
                locked_order.source_updated_at = utcnow() + timedelta(seconds=20)
                db.commit()
            source_update_finished.set()

        execution_thread = ThreadPoolExecutor(max_workers=2)
        execution_future = execution_thread.submit(execute_once)
        try:
            assert freshness_checked.wait(5), "execution did not reach freshness validation"
            update_future = execution_thread.submit(update_order)
            assert source_update_started.wait(2)
            assert not source_update_finished.wait(0.2), "source update bypassed the evidence lock"
            release_execution.set()
            execution_future.result(timeout=5)
            update_future.result(timeout=5)
        finally:
            release_execution.set()
            services.approval_freshness_differences = original_freshness
            execution_thread.shutdown(wait=True)
        assert source_update_finished.is_set()

        # Competing refresh clicks on one stale approval return one revision.
        with sessions() as db:
            case = Case(
                message="Where is my order?",
                category="order_status",
                confidence=80,
                draft="Old snapshot draft",
                status="needs_review",
                correlation_id="concurrent-refresh",
            )
            db.add(case)
            db.flush()
            refresh_source = case
            refresh_approval_row = create_approval(
                db,
                "support",
                "case",
                case.id,
                "send_reply",
                {
                    "customer_message": case.message,
                    "customer_email": None,
                    "case_order_ref": None,
                    "order_number": None,
                    "order_id": None,
                    "order_email": None,
                    "policy": settings.store_policies[case.category],
                    "order_fulfillment_status": None,
                    "order_financial_status": None,
                    "order_total": None,
                    "order_source_updated_at": None,
                    "category": case.category,
                    "confidence": case.confidence,
                    "draft": case.draft,
                    "missing_info": "Verified order reference",
                    "case_status": case.status,
                    "correlation_id": case.correlation_id,
                },
            )
            case.draft = "Current response draft"
            db.commit()
            refresh_id = refresh_approval_row.id

        def refresh_once(_):
            with sessions() as db:
                return refresh_approval(db, refresh_id, "test-operator").id

        with ThreadPoolExecutor(max_workers=6) as pool:
            replacement_ids = list(pool.map(refresh_once, range(6)))
        assert len(set(replacement_ids)) == 1, replacement_ids
        with sessions() as db:
            assert (
                db.scalar(
                    select(func.count(Approval.id)).where(
                        Approval.subject_id == refresh_source.id,
                        Approval.subject_type == "case",
                    )
                )
                == 2
            )

        def execute(_):
            with sessions() as db:
                execute_approved(db, db.get(Approval, aid))
                db.commit()

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(execute, range(6)))
        with sessions() as db:
            assert (
                db.scalar(
                    select(func.count(ActionExecution.id)).where(
                        ActionExecution.idempotency_key == f"approval:{aid}"
                    )
                )
                == 1
            )
            assert (
                db.scalar(
                    select(ActionExecution.attempts).where(
                        ActionExecution.idempotency_key == f"approval:{aid}"
                    )
                )
                == 1
            )

        # Concurrent duplicate assertions are idempotent; conflicting claims
        # serialize and leave exactly one immutable operator record.
        def ambiguous_case(correlation, *, execute_attempt=True):
            with sessions() as db:
                case = Case(
                    message="Synthetic ambiguous outcome",
                    category="order_status",
                    confidence=80,
                    draft="Reviewed draft",
                    status="needs_review",
                    missing_info="Verified order reference",
                    correlation_id=correlation,
                )
                db.add(case)
                db.flush()
                approval = create_approval(
                    db,
                    "support",
                    "case",
                    case.id,
                    "send_reply",
                    {
                        "order_number": None,
                        "order_id": None,
                        "customer_email": None,
                        "case_order_ref": None,
                        "order_email": None,
                        "customer_message": case.message,
                        "category": case.category,
                        "confidence": case.confidence,
                        "draft": case.draft,
                        "policy": settings.store_policies[case.category],
                        "order_fulfillment_status": None,
                        "order_financial_status": None,
                        "order_total": None,
                        "order_source_updated_at": None,
                        "missing_info": "Verified order reference",
                        "case_status": case.status,
                        "correlation_id": case.correlation_id,
                    },
                )
                decide_approval(db, approval.id, "approved", "test-operator")
                if execute_attempt:
                    execute_approved(db, approval, mock_outcome="ambiguous")
                    db.commit()
                return approval.id

        durable_id = ambiguous_case("concurrent-durable-attempt", execute_attempt=False)
        invocations = []

        class CheckpointAdapter:
            def execute(self, request):
                with sessions() as observer:
                    saved = observer.scalar(
                        select(ActionExecution).where(
                            ActionExecution.idempotency_key == request.idempotency_key
                        )
                    )
                    assert saved.state == "started" and saved.detail == ATTEMPT_CHECKPOINT
                    assert saved.evidence_hash == request.evidence_hash
                    assert saved.attempts == request.attempt == 1
                invocations.append(request.idempotency_key)
                return ActionResult("succeeded", "Synthetic confirmed outcome")

        def execute_durable(_):
            with sessions() as db:
                execute_approved(
                    db, db.get(Approval, durable_id), adapter=CheckpointAdapter(), durable=True
                )
                db.commit()

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(execute_durable, range(6)))
        assert invocations == [f"approval:{durable_id}"], invocations
        with sessions() as db:
            action = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{durable_id}"
                )
            )
            assert action.state == "succeeded" and action.attempts == 1
            assert db.get(Approval, durable_id).execution_status == "succeeded"
        print("PASS: concurrent scheduled actions observed durable preparation and invoked once")

        contradictory_id = ambiguous_case("concurrent-contradictory-terminal")
        with sessions() as db:
            original = db.get(Approval, contradictory_id)
            action = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{contradictory_id}"
                )
            )
            action.state = "retryable"
            original.execution_status = "queued"
            original.next_attempt_at = utcnow() - timedelta(seconds=1)
            db.commit()
            alternate = create_approval(
                db,
                original.kind,
                original.subject_type,
                original.subject_id,
                original.proposed_action,
                dict(original.supporting_facts),
                revision=2,
            )
            decide_approval(db, alternate.id, "approved", "test-operator")
            alternate_id = alternate.id

        denied_invocations = []

        class DeniedAdapter:
            def execute(self, request):
                denied_invocations.append(request.idempotency_key)
                return ActionResult("succeeded", "Unexpected synthetic outcome")

        def attempt_contradictory(approval_id):
            with sessions() as db:
                execute_approved(
                    db, db.get(Approval, approval_id), adapter=DeniedAdapter(), durable=True
                )
                db.commit()

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(attempt_contradictory, [contradictory_id, alternate_id] * 2))
        assert not denied_invocations, denied_invocations
        with sessions() as db:
            original = db.get(Approval, contradictory_id)
            alternate = db.get(Approval, alternate_id)
            assert original.execution_status == "evidence_changed"
            assert alternate.execution_status == "blocked_prior_outcome"
            action = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{contradictory_id}"
                )
            )
            assert action.state == "retryable" and action.attempts == 1
            assert alternate.attempts == 0
            assert (
                db.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{alternate_id}"
                    )
                )
                is None
            )
            for operation in (queue_approval_retry, refresh_approval):
                try:
                    operation(db, alternate_id, "test-operator")
                except ValueError:
                    db.rollback()
                else:
                    raise AssertionError("Contradictory execution allowed recovery")
        print("PASS: concurrent workers preserved contradictory terminal evidence without replay")

        changed_preparation_id = ambiguous_case(
            "concurrent-changed-preparation", execute_attempt=False
        )
        lock_wait = execution_service.bound_worker_lock_wait
        calls = 0

        def replace_preparation_after_commit(session):
            nonlocal calls
            calls += 1
            if calls == 2:
                with sessions() as writer:
                    prepared = writer.scalar(
                        select(Audit).where(
                            Audit.entity_type == "approval",
                            Audit.entity_id == changed_preparation_id,
                            Audit.event == "action_attempt_prepared",
                        )
                    )
                    assert prepared is not None
                    prepared.details = {**prepared.details, "action": "contradictory"}
                    writer.commit()
            lock_wait(session)

        with patch.object(
            execution_service, "bound_worker_lock_wait", replace_preparation_after_commit
        ):
            attempt_contradictory(changed_preparation_id)
        assert calls == 2 and not denied_invocations
        with sessions() as db:
            original = db.get(Approval, changed_preparation_id)
            assert original.execution_status == "ambiguous" and original.attempts == 1
            alternate = create_approval(
                db,
                original.kind,
                original.subject_type,
                original.subject_id,
                original.proposed_action,
                dict(original.supporting_facts),
                revision=2,
            )
            decide_approval(db, alternate.id, "approved", "test-operator")
            changed_alternate_id = alternate.id
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(attempt_contradictory, [changed_preparation_id, changed_alternate_id] * 2)
            )
        assert not denied_invocations
        with sessions() as db:
            alternate = db.get(Approval, changed_alternate_id)
            assert alternate.execution_status == "blocked_prior_outcome" and alternate.attempts == 0
        print("PASS: changed committed preparation denied invocation and concurrent replacement")

        interrupted_id = ambiguous_case("concurrent-unfinished-preparation", execute_attempt=False)

        class Interrupted(BaseException):
            pass

        class InterruptedAdapter:
            def execute(self, _request):
                raise Interrupted()

        with sessions() as db:
            try:
                execute_approved(
                    db, db.get(Approval, interrupted_id), adapter=InterruptedAdapter(), durable=True
                )
            except Interrupted:
                db.rollback()
            else:
                raise AssertionError("Synthetic interruption did not occur")
        with sessions() as db:
            original = db.get(Approval, interrupted_id)
            action = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{interrupted_id}"
                )
            )
            assert action.state == "started" and action.attempts == 1
            action.state = "retryable"
            original.execution_status = "queued"
            original.next_attempt_at = utcnow() - timedelta(seconds=1)
            db.commit()
            alternate = create_approval(
                db,
                original.kind,
                original.subject_type,
                original.subject_id,
                original.proposed_action,
                dict(original.supporting_facts),
                revision=2,
            )
            decide_approval(db, alternate.id, "approved", "test-operator")
            interrupted_alternate_id = alternate.id

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(attempt_contradictory, [interrupted_id, interrupted_alternate_id] * 2))
        assert not denied_invocations, denied_invocations
        with sessions() as db:
            assert db.get(Approval, interrupted_id).execution_status == "evidence_changed"
            alternate = db.get(Approval, interrupted_alternate_id)
            assert alternate.execution_status == "blocked_prior_outcome" and alternate.attempts == 0
            action = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{interrupted_id}"
                )
            )
            assert action.state == "retryable" and action.attempts == 1
            assert (
                db.scalar(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{interrupted_alternate_id}"
                    )
                )
                is None
            )
        print("PASS: unmatched durable preparation blocked concurrent original and replacement")

        mismatch_id = ambiguous_case("concurrent-mismatched-retry-contract", execute_attempt=False)
        with sessions() as db:
            original = db.get(Approval, mismatch_id)
            execute_approved(db, original, mock_outcome="retryable", durable=True)
            db.commit()
            assert original.execution_status == "retryable"
            outcome = db.scalar(
                select(Audit).where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == mismatch_id,
                    Audit.event == "action_execution_retryable",
                )
            )
            outcome.details = {**outcome.details, "evidence_hash": "contradictory"}
            original.next_attempt_at = utcnow() - timedelta(seconds=1)
            db.commit()
            alternate = create_approval(
                db,
                original.kind,
                original.subject_type,
                original.subject_id,
                original.proposed_action,
                dict(original.supporting_facts),
                revision=2,
            )
            decide_approval(db, alternate.id, "approved", "test-operator")
            mismatch_alternate_id = alternate.id

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(attempt_contradictory, [mismatch_id, mismatch_alternate_id] * 2))
        assert not denied_invocations, denied_invocations
        with sessions() as db:
            original = db.get(Approval, mismatch_id)
            alternate = db.get(Approval, mismatch_alternate_id)
            assert original.execution_status == "evidence_changed" and original.attempts == 1
            assert alternate.execution_status == "blocked_prior_outcome" and alternate.attempts == 0
        print("PASS: mismatched retry contract blocked concurrent original and replacement")

        orphan_id = ambiguous_case("concurrent-missing-latest-reconciliation")
        with sessions() as db:
            original = db.get(Approval, orphan_id)
            reconcile_approval_execution(
                db,
                orphan_id,
                "confirmed_not_executed",
                "Synthetic initial evidence showed no execution.",
                "SYNTH-ORPHAN-FIRST",
                "test-operator",
                synthetic=True,
            )
            latest = reconcile_approval_execution(
                db,
                orphan_id,
                "confirmed_completed",
                "Synthetic later evidence contradicts the first conclusion.",
                "SYNTH-ORPHAN-LATEST",
                "test-operator",
                synthetic=True,
            )
            assert latest.outcome == "conflicting_evidence"
            db.delete(latest)
            original.execution_status = "reconciled_not_executed"
            db.commit()
            alternate = create_approval(
                db,
                original.kind,
                original.subject_type,
                original.subject_id,
                original.proposed_action,
                dict(original.supporting_facts),
                revision=2,
            )
            decide_approval(db, alternate.id, "approved", "test-operator")
            orphan_alternate_id = alternate.id

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(attempt_contradictory, [orphan_id, orphan_alternate_id] * 2))
        assert not denied_invocations, denied_invocations
        with sessions() as db:
            alternate = db.get(Approval, orphan_alternate_id)
            assert alternate.execution_status == "blocked_prior_outcome" and alternate.attempts == 0
            assert (
                db.scalar(
                    select(func.count(Audit.id)).where(
                        Audit.entity_type == "approval",
                        Audit.entity_id == orphan_id,
                        Audit.event == "execution_outcome_reconciled",
                    )
                )
                == 2
            )
        print("PASS: missing latest reconciliation blocked concurrent replacement execution")

        def reconciliation_request(approval_id, outcome, explanation, reference):
            with sessions() as db:
                try:
                    result = reconcile_approval_execution(
                        db,
                        approval_id,
                        outcome,
                        explanation,
                        reference,
                        "test-operator",
                        synthetic=True,
                    )
                    return ("ok", result.outcome)
                except ValueError:
                    db.rollback()
                    return ("conflict", None)

        identical_id = ambiguous_case("concurrent-identical-reconciliation")
        identical = (
            identical_id,
            "confirmed_not_executed",
            "Concurrent review confirms the synthetic action did not execute.",
            "SYNTH-CONCURRENT-IDENTICAL",
        )
        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(lambda _: reconciliation_request(*identical), range(6)))
        assert outcomes == [("ok", "confirmed_not_executed")] * 6, outcomes
        with sessions() as db:
            original = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{identical_id}"
                )
            )
            assert original.state == "ambiguous" and original.attempts == 1
            assert (
                db.scalar(
                    select(func.count(ExecutionReconciliation.id)).where(
                        ExecutionReconciliation.approval_id == identical_id
                    )
                )
                == 1
            )

        conflicting_id = ambiguous_case("concurrent-conflicting-reconciliation")

        def conflicting_request(outcome):
            return reconciliation_request(
                conflicting_id,
                outcome,
                "Concurrent review records one supported operator conclusion.",
                f"SYNTH-CONCURRENT-{conflicting_id}",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(
                pool.map(conflicting_request, ["confirmed_completed", "confirmed_not_executed"])
            )
        assert all(result[0] == "ok" for result in outcomes), outcomes
        assert "conflicting_evidence" in [result[1] for result in outcomes], outcomes
        with sessions() as db:
            rows = db.scalars(
                select(ExecutionReconciliation)
                .where(ExecutionReconciliation.approval_id == conflicting_id)
                .order_by(ExecutionReconciliation.revision)
            ).all()
            assert len(rows) == 2 and rows[1].outcome == "conflicting_evidence", rows
            assert rows[1].previous_reconciliation_id == rows[0].id
            disputed = db.get(Approval, conflicting_id)
            assert disputed.execution_status == "disputed"
            first_outcome = rows[0].outcome

        # Replays of the first assertion must not silently settle a newer dispute.
        with ThreadPoolExecutor(max_workers=6) as pool:
            replays = list(pool.map(lambda _: conflicting_request(first_outcome), range(6)))
        assert replays == [("conflict", None)] * 6, replays
        with sessions() as db:
            rows = db.scalars(
                select(ExecutionReconciliation)
                .where(ExecutionReconciliation.approval_id == conflicting_id)
                .order_by(ExecutionReconciliation.revision)
            ).all()
            assert len(rows) == 2
            disputed = db.get(Approval, conflicting_id)
            assert disputed.execution_status == "disputed"
            resolved = reconcile_approval_execution(
                db,
                conflicting_id,
                "confirmed_not_executed",
                "A later locked review confirms the action did not execute.",
                f"SYNTH-CONCURRENT-RESOLVED-{conflicting_id}",
                "test-operator-2",
                synthetic=True,
            )
            assert resolved.revision == 3 and resolved.outcome == "confirmed_not_executed"
            assert resolved.previous_reconciliation_id == rows[1].id
            original = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{conflicting_id}"
                )
            )
            assert original.state == "ambiguous" and original.attempts == 1
            assert disputed.execution_status == "reconciled_not_executed"

        # Later evidence on the original execution and a replacement worker
        # serialize on the subject lock. Either the worker completes first, or
        # the contradictory evidence blocks it; neither order loses evidence.
        later_evidence_id = ambiguous_case("concurrent-replaced-evidence")
        with sessions() as db:
            reconcile_approval_execution(
                db,
                later_evidence_id,
                "confirmed_not_executed",
                "The first isolated review found no completed action.",
                "SYNTH-INITIAL-NO-ACTION",
                "test-operator",
                synthetic=True,
            )
            replacement = refresh_approval(db, later_evidence_id, "test-operator")
            later_replacement_id = replacement.id
            decide_approval(db, later_replacement_id, "approved", "test-operator")

        def append_later_evidence():
            with sessions() as db:
                return reconcile_approval_execution(
                    db,
                    later_evidence_id,
                    "confirmed_completed",
                    "Later independent evidence suggests the first action completed.",
                    "SYNTH-LATER-COMPLETION",
                    "test-operator",
                    synthetic=True,
                ).outcome

        def run_replacement():
            with sessions() as db:
                execute_approved(db, db.get(Approval, later_replacement_id))
                db.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            evidence_future = pool.submit(append_later_evidence)
            worker_future = pool.submit(run_replacement)
            assert evidence_future.result(timeout=10) == "conflicting_evidence"
            worker_future.result(timeout=10)
        with sessions() as db:
            original = db.get(Approval, later_evidence_id)
            replacement = db.get(Approval, later_replacement_id)
            assert original.execution_status == "disputed"
            assert (
                latest_reconciliations(db, [later_evidence_id])[later_evidence_id].outcome
                == "conflicting_evidence"
            )
            assert (
                unresolved_related_approvals(db, [later_replacement_id])[later_replacement_id]
                == later_evidence_id
            )
            rows, _, _, _ = recovery_page(
                db, category="uncertain", q=f"Approval #{later_evidence_id}"
            )
            assert recovery_counts(db)["uncertain"] >= 1
            assert any(item["record_id"] == later_evidence_id for item in rows)
            recorded = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{later_replacement_id}"
                )
            )
            assert (
                replacement.execution_status == "succeeded" and recorded and recorded.attempts == 1
            ) or (replacement.execution_status == "blocked_prior_outcome" and recorded is None)
            original_execution = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{later_evidence_id}"
                )
            )
            assert original_execution.state == "ambiguous" and original_execution.attempts == 1
            reconcile_approval_execution(
                db,
                later_evidence_id,
                "confirmed_completed",
                "A final independent review supports the completion conclusion.",
                "SYNTH-FINAL-COMPLETION",
                "test-operator",
                synthetic=True,
            )
            assert (
                related_approval_ids(
                    db, [later_replacement_id], ("succeeded", "reconciled_completed")
                )[later_replacement_id]
                == later_evidence_id
            )
            execute_approved(db, replacement)
            db.commit()
            assert (
                replacement.execution_status == "succeeded" and recorded and recorded.attempts == 1
            ) or (replacement.execution_status == "blocked_prior_outcome" and recorded is None)

        decision_replay_id = ambiguous_case("concurrent-preview-decision-replay")
        with sessions() as db:
            reconcile_approval_execution(
                db,
                decision_replay_id,
                "confirmed_not_executed",
                "The earlier action was not completed according to the isolated ledger.",
                "SYNTH-DECISION-REPLAY",
                "test-operator",
                synthetic=True,
            )
            replay_replacement_id = refresh_approval(db, decision_replay_id, "test-operator").id

        def decide_with_attempt(_):
            with sessions() as db:
                return decide_approval(
                    db,
                    replay_replacement_id,
                    "approved",
                    "test-operator",
                    on_approved=lambda session, approval, actor: execute_approved(
                        session, approval, mock_outcome="retryable"
                    ),
                ).execution_status

        with ThreadPoolExecutor(max_workers=6) as pool:
            replay_states = list(pool.map(decide_with_attempt, range(6)))
        assert replay_states == ["retryable"] * 6, replay_states
        with sessions() as db:
            replay_execution = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{replay_replacement_id}"
                )
            )
            assert replay_execution.state == "retryable" and replay_execution.attempts == 1

        blocked_id = ambiguous_case("concurrent-blocker-release")
        with sessions() as db:
            blocker = db.get(Approval, blocked_id)
            queued_approval = create_approval(
                db,
                blocker.kind,
                blocker.subject_type,
                blocker.subject_id,
                blocker.proposed_action,
                dict(blocker.supporting_facts),
                revision=2,
            )
            decide_approval(db, queued_approval.id, "approved", "test-operator")
            execute_approved(db, queued_approval)
            db.commit()
            queued_id = queued_approval.id
            assert queued_approval.execution_status == "blocked_prior_outcome"

        def resolve_blocker():
            with sessions() as db:
                return reconcile_approval_execution(
                    db,
                    blocked_id,
                    "confirmed_not_executed",
                    "The isolated ledger confirms the earlier mock did not execute.",
                    f"SYNTH-RELEASE-{blocked_id}",
                    "test-operator",
                    synthetic=True,
                ).outcome

        def release_new_approval():
            with sessions() as db:
                try:
                    return queue_approval_retry(db, queued_id, "test-operator").execution_status
                except ValueError:
                    db.rollback()
                    return "still_blocked"

        with ThreadPoolExecutor(max_workers=2) as pool:
            release_results = list(
                pool.map(lambda fn: fn(), (resolve_blocker, release_new_approval))
            )
        assert release_results[0] == "confirmed_not_executed", release_results
        with sessions() as db:
            queued_approval = db.get(Approval, queued_id)
            if queued_approval.execution_status == "blocked_prior_outcome":
                queue_approval_retry(db, queued_id, "test-operator")
            assert queued_approval.execution_status == "queued"
            execute_approved(db, queued_approval)
            db.commit()
            assert queued_approval.execution_status == "succeeded"
            original = db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{blocked_id}"
                )
            )
            assert original.state == "ambiguous" and original.attempts == 1

        verify_intake_contention(sessions, raw, headers)
        verify_equal_timestamp_conflict(sessions)
        verify_partial_order_updates(sessions)
        verify_late_order_link(sessions)
        verify_observation_contention(isolated, sessions)
        verify_selected_store_scope(sessions)
        verify_cached_receipt_state(sessions)
        measure_workflow_index(isolated)
        print(
            "PASS: concurrent webhook duplicates, duplicate workers, first-insert/out-of-order races, conflicting support request-key reuse, repeated and conflicting approval decisions, source freshness locking, refresh/execution and retry/execution races, concurrent replacement requests, immutable reconciliation follow-ups, later evidence racing replacement execution, duplicate decision callbacks, concurrent blocker resolution/requeue, and repeated execution."
        )
    finally:
        settings.shopify_webhook_secret = old_secret
        main.app.dependency_overrides.pop(get_db, None)
        isolated.dispose()
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))


if __name__ == "__main__":
    run()
