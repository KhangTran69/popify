"""Verify a separate runtime login using disposable PostgreSQL and synthetic rows."""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app import main
from app.config import settings
from app.db import configure_monitor_transaction, engine, get_db
from app.identity import manage_account
from app.models import ActionExecution, Approval, Case, Order, utcnow
from app.schema import ledger_is_current
from scripts import check_operations
from scripts.migrate import migrate
from scripts.runtime_role import configure_runtime_role


def expect_denied(target, statement):
    try:
        with target.begin() as connection:
            connection.exec_driver_sql(statement)
    except DBAPIError as exc:
        assert getattr(exc.orig, "sqlstate", None) == "42501", exc
    else:
        raise AssertionError("Restricted runtime login accepted a prohibited operation")


def csrf(client):
    match = re.search(r'name="csrf_token" value="([^"]+)', client.get("/login").text)
    assert match is not None
    return match.group(1)


def sign_in(client, username, password):
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return csrf(client)


def verify_managed_journey(runtime):
    sessions = sessionmaker(runtime, expire_on_commit=False)
    password = "synthetic-runtime-verification-password"
    with sessions() as db:
        for role in ("admin", "support", "reviewer"):
            manage_account(db, "runtime-" + role, "create", role=role, password=password)

    def override():
        with sessions() as db:
            yield db

    worker_headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    with (
        patch.object(main, "engine", runtime),
        patch.object(settings, "require_restricted_runtime", True),
        patch.dict(main.app.dependency_overrides, {get_db: override}),
        TestClient(main.app, base_url="https://testserver", follow_redirects=False) as support,
        TestClient(main.app, base_url="https://testserver", follow_redirects=False) as reviewer,
    ):
        assert support.get("/ready").status_code == 200
        assert "popify_database_metrics_available 1" in support.get("/metrics").text
        support_token = sign_in(support, "runtime-support", password)
        reviewer_token = sign_in(reviewer, "runtime-reviewer", password)
        now = utcnow().isoformat()
        raw = json.dumps(
            {"id": "runtime-signed-order", "created_at": now, "updated_at": now}
        ).encode()
        signature = base64.b64encode(
            hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
        ).decode()
        signed_headers = {
            "X-Shopify-Hmac-SHA256": signature,
            "X-Shopify-Webhook-Id": "runtime-signed-order",
            "X-Shopify-Event-Id": "runtime-signed-order",
            "X-Shopify-Shop-Domain": settings.shopify_store_domain,
            "X-Shopify-Topic": "orders/create",
        }
        accepted = support.post("/webhooks/shopify/orders", content=raw, headers=signed_headers)
        assert accepted.status_code == 202
        replay = support.post("/webhooks/shopify/orders", content=raw, headers=signed_headers)
        assert replay.status_code == 200
        assert replay.json()["delivery_id"] == accepted.json()["delivery_id"]
        processed = support.post(
            f"/api/n8n/process-delivery/{accepted.json()['delivery_id']}",
            headers=worker_headers,
        )
        assert processed.status_code == 200 and processed.json()["status"] == "processed"
        response = support.post(
            "/support",
            data={
                "csrf_token": support_token,
                "message": "Where is my synthetic order?",
                "request_key": "runtime-role-case",
            },
        )
        assert response.status_code == 303
        worker = support.post("/api/n8n/triage-next", headers=worker_headers)
        assert worker.status_code == 200 and worker.json()["status"] == "needs_review"
        with sessions() as db:
            assert db.scalar(select(Order).where(Order.external_id == "runtime-signed-order"))
            case = db.scalar(select(Case).where(Case.request_key == "runtime-role-case"))
            approval = db.scalar(
                select(Approval).where(
                    Approval.subject_type == "case",
                    Approval.subject_id == case.id,
                    Approval.proposed_action == "send_reply",
                )
            )
            approval_id = approval.id
        url = f"/approvals/{approval_id}/decision"
        assert (
            support.post(
                url, data={"csrf_token": support_token, "decision": "approved"}
            ).status_code
            == 403
        )
        assert (
            reviewer.post(
                url, data={"csrf_token": reviewer_token, "decision": "approved"}
            ).status_code
            == 303
        )
        for _ in range(2):
            assert (
                support.post("/api/n8n/delayed-exceptions", headers=worker_headers).status_code
                == 200
            )
        with sessions() as db:
            approval = db.get(Approval, approval_id)
            executions = list(
                db.scalars(
                    select(ActionExecution).where(
                        ActionExecution.idempotency_key == f"approval:{approval_id}"
                    )
                )
            )
            assert approval.actor == "runtime-reviewer" and approval.status == "approved"
            assert len(executions) == 1 and executions[0].state == "succeeded"
    print("PASS: restricted login supports real managed HTTP intake, review and mock execution.")


def verify_readiness_drift(owner, runtime, schema, role):
    sessions = sessionmaker(runtime)

    def override():
        with sessions() as db:
            yield db

    with (
        patch.object(main, "engine", runtime),
        patch.object(settings, "require_restricted_runtime", True),
        patch.dict(main.app.dependency_overrides, {get_db: override}),
        TestClient(main.app, base_url="https://testserver") as client,
    ):
        assert client.get("/ready").status_code == 200
        with owner.begin() as connection:
            connection.exec_driver_sql(
                f'GRANT UPDATE (actor) ON "{schema}".audit_events TO "{role}"'
            )
        try:
            assert client.get("/live").status_code == 200
            response = client.get("/ready")
            assert response.status_code == 503 and response.json() == {"status": "not_ready"}
            snapshot = {"status": "healthy", "alerts": []}
            with sessions() as db:
                configure_monitor_transaction(db)
                check_operations.check_runtime_grants(db, snapshot)
            assert [item["code"] for item in snapshot["alerts"]] == ["runtime_grants_unverified"]
        finally:
            with owner.begin() as connection:
                connection.exec_driver_sql(
                    f'REVOKE UPDATE (actor) ON "{schema}".audit_events FROM "{role}"'
                )
        assert client.get("/ready").status_code == 200
        recovered = {"status": "healthy", "alerts": []}
        with sessions() as db:
            configure_monitor_transaction(db)
            check_operations.check_runtime_grants(db, recovered)
        assert not recovered["alerts"]
    print("PASS: restricted readiness and monitor detect grant drift and verified recovery.")


def verify_restricted_startup_denied(target):
    with (
        patch.object(main, "engine", target),
        patch.object(settings, "require_restricted_runtime", True),
    ):
        try:
            with TestClient(main.app, base_url="https://testserver"):
                pass
        except RuntimeError as exc:
            assert str(exc) == "Cannot verify restricted database runtime login at API startup."
        else:
            raise AssertionError("Restricted startup accepted an excessive database role")


def run():
    if (
        os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1"
        or os.environ.get("POPIFY_ENV") != "production"
        or not settings.managed_identity
        or settings.shopify_webhook_secret != "synthetic-ci-only-shopify-signature-secret"
        or settings.shopify_store_domain != "demo.myshopify.com"
        or engine.dialect.name != "postgresql"
        or settings.llm_mode != "mock"
        or settings.allow_external_ai
        or settings.shopify_admin_token
        or settings.openai_api_key
    ):
        raise RuntimeError("Requires explicitly disposable PostgreSQL and mock-only settings.")
    suffix = uuid.uuid4().hex
    schema = "runtime_verify_" + suffix
    role = "runtime_login_" + suffix
    password = secrets.token_hex(32)
    options = {"options": f"-csearch_path={schema}"}
    owner = create_engine(engine.url, connect_args=options, hide_parameters=True)
    runtime = create_engine(
        engine.url.set(username=role, password=password),
        connect_args=options,
        hide_parameters=True,
    )
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            connection.exec_driver_sql(f"""CREATE ROLE "{role}" LOGIN PASSWORD '{password}'""")
        migrate(owner)
        with owner.begin() as connection:
            try:
                configure_runtime_role(connection, role, schema)
            except RuntimeError as exc:
                assert "missing required application grants" in str(exc)
            else:
                raise AssertionError("Unprovisioned runtime login was accepted")
            configure_runtime_role(connection, role, schema, apply=True)
        with owner.begin() as connection:
            configure_runtime_role(connection, role, schema)
            configure_runtime_role(connection, role, schema, apply=True)
        with runtime.begin() as connection:
            assert connection.exec_driver_sql("SELECT current_user").scalar_one() == role
            assert ledger_is_current(connection)
            order_id = connection.exec_driver_sql(
                """
                INSERT INTO orders
                    (shop_domain, external_id, order_number, currency, total,
                     fulfillment_status, financial_status, created_at, source_updated_at, payload)
                VALUES ('demo.myshopify.com', 'synthetic', '#synthetic', 'USD', '1.00',
                        'unfulfilled', 'paid', now(), now(), '{}')
                RETURNING id
                """
            ).scalar_one()
            connection.execute(
                text("UPDATE orders SET total = '2.00' WHERE id = :id"), {"id": order_id}
            )
            assert (
                connection.execute(
                    text("SELECT total FROM orders WHERE id = :id FOR UPDATE"), {"id": order_id}
                ).scalar_one()
                == "2.00"
            )
            connection.exec_driver_sql(
                """
                INSERT INTO audit_events
                    (correlation_id, entity_type, entity_id, event, actor, details, created_at)
                VALUES ('synthetic-runtime', 'verification', 1, 'verified', 'verifier', '{}', now())
                """
            )
            account_id = connection.exec_driver_sql(
                """
                INSERT INTO operator_accounts (username, role, password_hash)
                VALUES ('synthetic-runtime', 'support', 'not-a-real-password') RETURNING id
                """
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO operator_sessions (token_hash, account_id, expires_at) "
                    "VALUES ('synthetic-token', :account, now())"
                ),
                {"account": account_id},
            )
            connection.exec_driver_sql("DELETE FROM operator_sessions WHERE expires_at <= now()")
        for statement in (
            "ALTER TABLE audit_events DISABLE TRIGGER ALL",
            "UPDATE audit_events SET actor = 'tampered'",
            "DELETE FROM audit_events",
            "TRUNCATE audit_events",
            "DELETE FROM orders",
            "DELETE FROM deliveries",
            "DELETE FROM support_cases",
            "DELETE FROM approvals",
            "DELETE FROM action_executions",
            "DELETE FROM execution_reconciliations",
            "TRUNCATE deliveries",
            "TRUNCATE support_cases",
            "TRUNCATE approvals",
            "TRUNCATE action_executions",
            "UPDATE execution_reconciliations SET explanation = 'tampered'",
            "DELETE FROM schema_migrations",
            "CREATE TABLE unauthorized_table (id integer)",
            "SELECT setval('audit_events_id_seq', 100)",
        ):
            expect_denied(runtime, statement)
        with runtime.connect() as connection:
            assert ledger_is_current(connection)
            assert (
                connection.exec_driver_sql(
                    "SELECT actor FROM audit_events WHERE correlation_id = 'synthetic-runtime'"
                ).scalar_one()
                == "verifier"
            )
        # An overly permissive column-level grant must be rejected, not silently
        # accepted or removed. Roll back the test grant afterwards.
        with owner.connect() as connection:
            transaction = connection.begin()
            try:
                connection.exec_driver_sql(
                    f'GRANT UPDATE (actor) ON "{schema}".audit_events TO "{role}"'
                )
                try:
                    configure_runtime_role(connection, role, schema, apply=True)
                except RuntimeError as exc:
                    assert "excessive UPDATE" in str(exc)
                else:
                    raise AssertionError("Excessive column privilege was accepted")
            finally:
                transaction.rollback()
        with owner.begin() as connection:
            configure_runtime_role(connection, role, schema)
        print(
            "PASS: separate runtime login can process records but cannot rewrite protected history or DDL."
        )
        verify_restricted_startup_denied(owner)
        with owner.begin() as connection:
            connection.exec_driver_sql(
                f'GRANT UPDATE (actor) ON "{schema}".audit_events TO "{role}"'
            )
        try:
            verify_restricted_startup_denied(runtime)
        finally:
            with owner.begin() as connection:
                connection.exec_driver_sql(
                    f'REVOKE UPDATE (actor) ON "{schema}".audit_events FROM "{role}"'
                )
        verify_managed_journey(runtime)
        verify_readiness_drift(owner, runtime, schema, role)
        print("PASS: restricted API startup rejects migration ownership and excess grants.")
    finally:
        runtime.dispose()
        owner.dispose()
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')


if __name__ == "__main__":
    run()
