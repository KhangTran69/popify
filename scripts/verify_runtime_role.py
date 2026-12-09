"""Verify a separate runtime login using disposable PostgreSQL and synthetic rows."""

import os
import secrets
import uuid

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.db import engine
from app.schema import ledger_is_current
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


def run():
    if (
        os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1"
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
            assert connection.execute(
                text("SELECT total FROM orders WHERE id = :id FOR UPDATE"), {"id": order_id}
            ).scalar_one() == "2.00"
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
            "UPDATE execution_reconciliations SET explanation = 'tampered'",
            "DELETE FROM schema_migrations",
            "CREATE TABLE unauthorized_table (id integer)",
            "SELECT setval('audit_events_id_seq', 100)",
        ):
            expect_denied(runtime, statement)
        with runtime.connect() as connection:
            assert ledger_is_current(connection)
            assert connection.exec_driver_sql(
                "SELECT actor FROM audit_events WHERE correlation_id = 'synthetic-runtime'"
            ).scalar_one() == "verifier"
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
        print("PASS: separate runtime login can process records but cannot rewrite protected history or DDL.")
    finally:
        runtime.dispose()
        owner.dispose()
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')


if __name__ == "__main__":
    run()
