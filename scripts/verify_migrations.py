"""Verify fresh, populated, concurrent and interrupted PostgreSQL upgrades."""

import asyncio
import shutil
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app import main, schema
from app.config import settings
from app.db import engine
from app.identity import manage_account, managed_login, session_account
from app.models import ActionExecution, Approval, Audit, Case
from app.schema import ledger_is_current
from app.services import decide_approval, execute_approved, process_support, queue_support
from scripts.migrate import migrate, migrate_for_startup
from scripts.verify_audit_checkpoint import verify_audit_checkpoint

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def apply(connection, path):
    connection.exec_driver_sql(path.read_text(encoding="utf-8"))


def verify_audit_append_only(target):
    """Prove the runtime database path cannot rewrite or remove persisted audit facts."""
    correlation = "synthetic-append-only-" + uuid.uuid4().hex
    with target.begin() as connection:
        audit_id = connection.execute(
            text(
                """
                INSERT INTO audit_events
                    (correlation_id, entity_type, entity_id, event, actor, details, created_at)
                VALUES
                    (:correlation, 'verification', 1, 'synthetic_evidence', 'verifier',
                     '{}', now())
                RETURNING id
                """
            ),
            {"correlation": correlation},
        ).scalar_one()
    for statement in (
        "UPDATE audit_events SET actor = 'tampered' WHERE id = :id",
        "DELETE FROM audit_events WHERE id = :id",
        "TRUNCATE audit_events",
    ):
        try:
            with target.begin() as connection:
                connection.execute(text(statement), {"id": audit_id})
        except DBAPIError as exc:
            assert getattr(exc.orig, "sqlstate", None) == "55000", exc
        else:
            raise AssertionError(f"Audit mutation unexpectedly succeeded: {statement}")
    with target.connect() as connection:
        assert connection.execute(
            text(
                """
                SELECT event, actor
                FROM audit_events
                WHERE id = :id AND correlation_id = :correlation
                """
            ),
            {"id": audit_id, "correlation": correlation},
        ).one() == ("synthetic_evidence", "verifier")


def verify_api_schema_startup(target, *, expected_current):
    """Exercise the real API lifespan without a migrator or listening socket."""

    async def start():
        async with main.lifespan(main.app):
            pass

    with patch.object(main, "engine", target), patch.object(settings, "managed_identity", True):
        try:
            asyncio.run(start())
        except RuntimeError as exc:
            assert not expected_current, str(exc)
            assert "migration ledger" in str(exc), str(exc)
        else:
            assert expected_current, "API started against an incompatible migration ledger"


def verify_transactional_upgrade(target, migrations):
    """Run the production migration entrypoint against a real prior ledger."""
    legacy = [item for item in migrations if item.name < "0009_operator_identity.sql"]
    pending = [item for item in migrations if item.name >= "0009_operator_identity.sql"]
    assert pending and pending[0].name == "0009_operator_identity.sql"
    verify_api_schema_startup(target, expected_current=False)
    with tempfile.TemporaryDirectory(prefix="popify-migration-") as temporary:
        root = Path(temporary)
        for migration in legacy:
            shutil.copyfile(migration, root / migration.name)
        with patch.object(schema, "MIGRATIONS", root):
            migrate(target)
        with target.begin() as connection:
            connection.exec_driver_sql("""
                INSERT INTO orders
                    (shop_domain, external_id, order_number, currency, total,
                     fulfillment_status, financial_status, created_at, source_updated_at, payload)
                VALUES ('demo.myshopify.com', 'upgrade-fixture', '#UPGRADE', 'USD', '12.34',
                        'unfulfilled', 'paid', now(), now(), '{}')
            """)
            assert not ledger_is_current(connection)
        verify_api_schema_startup(target, expected_current=False)
        for migration in pending:
            shutil.copyfile(migration, root / migration.name)
        invalid = root / "9999_disposable_failure.sql"
        invalid.write_text("CREATE TABLE rollback_probe (id INTEGER); SELECT 1 / 0;")
        with patch.object(schema, "MIGRATIONS", root):
            try:
                migrate(target)
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "22012"
            else:
                raise AssertionError("Invalid migration unexpectedly committed")
        with target.connect() as connection:
            assert schema.applied_versions(connection) == [item.name for item in legacy]
            for table in (
                "operator_accounts",
                "operator_sessions",
                "login_buckets",
                "rollback_probe",
            ):
                assert (
                    connection.execute(
                        text("SELECT to_regclass(:table)"), {"table": table}
                    ).scalar_one()
                    is None
                )
            assert (
                connection.exec_driver_sql(
                    "SELECT total FROM orders WHERE external_id = 'upgrade-fixture'"
                ).scalar_one()
                == "12.34"
            )
        # A deployment with invalid production configuration must not apply DDL.
        with (
            patch.dict(
                "os.environ",
                {
                    "POPIFY_ENV": "production",
                    "COOKIE_SECURE": "true",
                    "N8N_ENCRYPTION_KEY": "synthetic-upgrade-encryption-key-32-characters",
                },
            ),
            patch.object(settings, "managed_identity", True),
            patch.object(settings, "app_secret", "synthetic-upgrade-app-secret-32-characters"),
            patch.object(
                settings, "n8n_webhook_secret", "synthetic-upgrade-worker-secret-32-characters"
            ),
            patch.object(settings, "shopify_webhook_secret", ""),
            patch.object(settings, "llm_mode", "mock"),
            patch.object(settings, "allow_external_ai", False),
        ):
            with patch.dict("os.environ", {"COOKIE_SECURE": "false"}):
                try:
                    migrate_for_startup(target)
                except RuntimeError as exc:
                    assert "COOKIE_SECURE" in str(exc)
                else:
                    raise AssertionError("Invalid deployment migrated the database")
            with target.connect() as connection:
                assert schema.applied_versions(connection) == [item.name for item in legacy]
                assert (
                    connection.exec_driver_sql(
                        "SELECT to_regclass('operator_accounts')"
                    ).scalar_one()
                    is None
                )
                assert (
                    connection.exec_driver_sql(
                        "SELECT total FROM orders WHERE external_id = 'upgrade-fixture'"
                    ).scalar_one()
                    == "12.34"
                )
            # Correct configuration and use the actual startup path, not a ledger edit.
            migrate_for_startup(target)
            migrate_for_startup(target)
            verify_api_schema_startup(target, expected_current=True)
        with target.connect() as connection:
            assert ledger_is_current(connection)
            assert (
                connection.exec_driver_sql(
                    "SELECT total FROM orders WHERE external_id = 'upgrade-fixture'"
                ).scalar_one()
                == "12.34"
            )
            assert (
                connection.exec_driver_sql("SELECT count(*) FROM operator_accounts").scalar_one()
                == 0
            )

        # A stalled migration lock must not allow competing DDL or alter the ledger.
        with target.begin() as blocker:
            blocker.execute(text("SELECT pg_advisory_xact_lock(607291042)"))
            try:
                migrate(target)
            except DBAPIError as exc:
                assert getattr(exc.orig, "sqlstate", None) == "55P03"
            else:
                raise AssertionError("Contended migration did not fail closed")
        migrate(target)
        with target.connect() as connection:
            assert ledger_is_current(connection)
    print("PASS: populated ledger upgrade, failed DDL rollback and contended startup recovery")
    print(
        "PASS: incompatible production configuration rejected before migration; safe startup resumed"
    )


def verify_identity_and_execution_upgrade(target, migrations):
    """Advance a populated 0009 ledger through the current real migration runner."""
    legacy = [item for item in migrations if item.name < "0010_delivery_event_scope.sql"]
    assert legacy[-1].name == "0009_operator_identity.sql"
    sessions = sessionmaker(target, expire_on_commit=False)
    with tempfile.TemporaryDirectory(prefix="popify-identity-upgrade-") as temporary:
        root = Path(temporary)
        for migration in legacy:
            shutil.copyfile(migration, root / migration.name)
        with patch.object(schema, "MIGRATIONS", root):
            migrate(target)
        with sessions() as db:
            password = "synthetic-upgrade-only-password"
            manage_account(db, "upgrade-reviewer", "create", role="reviewer", password=password)
            _, revoked, wait = managed_login(db, "upgrade-reviewer", password, "synthetic-upgrade")
            assert revoked and not wait
            manage_account(db, "upgrade-reviewer", "revoke")
            _, active, wait = managed_login(db, "upgrade-reviewer", password, "synthetic-upgrade")
            assert active and not wait and revoked != active
            case = queue_support(db, "Synthetic upgrade inquiry", None, None, "upgrade-completed")
            case_id = case.id
            process_support(db, case)
            approval = db.scalar(
                select(Approval).where(
                    Approval.subject_type == "case", Approval.subject_id == case_id
                )
            )
            approval_id = approval.id
            decide_approval(db, approval_id, "approved", "upgrade-reviewer")
            execute_approved(db, approval, durable=True)
            db.commit()
            execution_key = f"approval:{approval_id}"
            execution = db.scalar(
                select(ActionExecution).where(ActionExecution.idempotency_key == execution_key)
            )
            assert execution and execution.state == "succeeded" and execution.attempts == 1
            evidence = approval.evidence_hash
            queued = queue_support(
                db, "Synthetic pending upgrade inquiry", None, None, "upgrade-queued"
            )
            queued_id = queued.id
            assert not ledger_is_current(db)
        migrate(target)
        with target.connect() as connection, patch.object(schema, "MIGRATIONS", root):
            assert not ledger_is_current(connection)
            try:
                schema.pending_migrations(connection)
            except RuntimeError as exc:
                assert "not a prefix" in str(exc)
            else:
                raise AssertionError("Older migration bundle accepted the upgraded ledger")
        with sessions() as db:
            assert ledger_is_current(db)
            assert session_account(db, revoked) is None
            assert session_account(db, active).role == "reviewer"
            original = queue_support(
                db, "Synthetic upgrade inquiry", None, None, "upgrade-completed"
            )
            assert original.id == case_id and original.status == "resolved_mock"
            approval = db.get(Approval, approval_id)
            assert approval.actor == "upgrade-reviewer" and approval.evidence_hash == evidence
            execute_approved(db, approval, durable=True)
            db.commit()
            execution = db.scalar(
                select(ActionExecution).where(ActionExecution.idempotency_key == execution_key)
            )
            assert execution.state == "succeeded" and execution.attempts == 1
            assert (
                db.scalar(
                    select(func.count())
                    .select_from(Audit)
                    .where(
                        Audit.entity_type == "approval",
                        Audit.entity_id == approval_id,
                        Audit.event == "action_execution_succeeded",
                    )
                )
                == 1
            )
            queued = db.get(Case, queued_id)
            assert queued.status == "queued"
            process_support(db, queued)
            pending = db.scalar(
                select(Approval).where(
                    Approval.subject_type == "case", Approval.subject_id == queued_id
                )
            )
            assert pending.status == "pending" and pending.execution_status == "not_started"
            assert not db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{pending.id}"
                )
            )
        verify_audit_append_only(target)
    print("PASS: populated 0009 upgrade preserves revocation, approval evidence and idempotency")
    print(
        "PASS: PostgreSQL rejects audit updates, deletes and truncation after fresh and upgrade paths"
    )


def run():
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Migration verification requires PostgreSQL")
    schemas = [
        "migration_fresh_" + uuid.uuid4().hex,
        "migration_upgrade_" + uuid.uuid4().hex,
        "migration_concurrent_" + uuid.uuid4().hex,
        "migration_rollback_" + uuid.uuid4().hex,
        "migration_identity_upgrade_" + uuid.uuid4().hex,
    ]
    isolated_engines = []
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    migration_0007 = MIGRATIONS / "0007_execution_reconciliation.sql"
    migration_0008 = MIGRATIONS / "0008_reconciliation_followups.sql"
    try:
        with engine.begin() as connection:
            for schema_name in schemas:
                connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
        for index, schema_name in enumerate(schemas[:2]):
            isolated = create_engine(
                settings.database_url,
                connect_args={"options": f"-csearch_path={schema_name}"},
            )
            isolated_engines.append(isolated)
            with isolated.begin() as connection:
                if index == 0:
                    for migration in migrations:
                        apply(connection, migration)
                    assert (
                        connection.exec_driver_sql(
                            "SELECT count(*) FROM execution_reconciliations"
                        ).scalar_one()
                        == 0
                    )
                    columns = (
                        connection.exec_driver_sql("""
                        SELECT column_name FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'execution_reconciliations'
                    """)
                        .scalars()
                        .all()
                    )
                    assert {"revision", "previous_reconciliation_id", "asserted_outcome"}.issubset(
                        columns
                    )
                else:
                    # Simulate a populated schema at 0006, then preserve a legacy
                    # ambiguous approval and reconciliation while applying 0007/0008.
                    for migration in migrations:
                        if migration.name >= "0007_execution_reconciliation.sql":
                            break
                        apply(connection, migration)
                    connection.exec_driver_sql("""
                        INSERT INTO approvals
                            (kind, subject_type, subject_id, proposed_action, supporting_facts,
                             status, actor, decision_at, execution_status, attempts,
                             failure_detail, created_at, next_attempt_at, evidence_hash, revision)
                        VALUES ('support', 'case', 1, 'send_reply', '{"draft":"historical"}',
                                'approved', 'legacy-operator', now(), 'ambiguous', 1,
                                'historical uncertain outcome', now(), NULL, NULL, 1)
                    """)
                    connection.exec_driver_sql("""
                        INSERT INTO action_executions
                            (idempotency_key, state, attempts, detail, created_at, updated_at,
                             proposed_action, evidence_hash)
                        VALUES ('approval:1', 'ambiguous', 1, 'historical timeout', now(), now(),
                                'send_reply', NULL)
                    """)
                    apply(connection, migration_0007)
                    old_id = connection.exec_driver_sql("""
                        INSERT INTO execution_reconciliations
                            (action_execution_id, approval_id, outcome, explanation, reference,
                             actor, correlation_id, synthetic, created_at)
                        VALUES (1, 1, 'still_unknown', 'Historical operator uncertainty.', NULL,
                                'legacy-operator', 'approval:1', FALSE, now())
                        RETURNING id
                    """).scalar_one()
                    apply(connection, migration_0008)
                    for migration in migrations:
                        if migration.name > migration_0008.name:
                            apply(connection, migration)
                    row = connection.execute(
                        text("""
                        SELECT a.status, a.execution_status, a.actor, a.attempts,
                               e.state, e.attempts,
                               (SELECT count(*) FROM execution_reconciliations)
                        FROM approvals a CROSS JOIN action_executions e
                        WHERE a.id = 1 AND e.idempotency_key = 'approval:1'
                    """)
                    ).one()
                    assert row == (
                        "approved",
                        "ambiguous",
                        "legacy-operator",
                        1,
                        "ambiguous",
                        1,
                        1,
                    ), row
                    historical = connection.exec_driver_sql(
                        """
                        SELECT revision, outcome, previous_reconciliation_id
                        FROM execution_reconciliations WHERE id = %s
                    """,
                        (old_id,),
                    ).one()
                    assert historical == (1, "still_unknown", None), historical
                    connection.exec_driver_sql(
                        """
                        INSERT INTO execution_reconciliations
                            (action_execution_id, approval_id, revision, previous_reconciliation_id,
                             outcome, explanation, reference, actor, correlation_id, synthetic, created_at)
                        VALUES (1, 1, 2, %s, 'confirmed_not_executed',
                                'Later evidence confirms non-execution.', 'SYNTH-VERIFY',
                                'operator-2', 'approval:1', FALSE, now())
                    """,
                        (old_id,),
                    )
                    result = connection.exec_driver_sql("""
                        SELECT count(*), max(revision), min(actor), max(outcome)
                        FROM execution_reconciliations WHERE approval_id = 1
                    """).one()
                    assert result == (2, 2, "legacy-operator", "still_unknown"), result
                assert (
                    connection.exec_driver_sql(
                        "SELECT count(*) FROM operator_accounts"
                    ).scalar_one()
                    == 0
                )
                assert (
                    connection.exec_driver_sql(
                        "SELECT count(*) FROM operator_sessions"
                    ).scalar_one()
                    == 0
                )
        verify_audit_append_only(isolated_engines[0])
        verify_audit_append_only(isolated_engines[1])
        verify_audit_checkpoint(isolated_engines[1])
        concurrent = create_engine(
            settings.database_url, connect_args={"options": f"-csearch_path={schemas[2]}"}
        )
        isolated_engines.append(concurrent)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: migrate(concurrent), range(2)))
        with concurrent.connect() as connection:
            versions = (
                connection.exec_driver_sql("SELECT version FROM schema_migrations ORDER BY version")
                .scalars()
                .all()
            )
            assert versions == [migration.name for migration in migrations]
            assert (
                connection.exec_driver_sql("SELECT count(*) FROM operator_accounts").scalar_one()
                == 0
            )
        with concurrent.begin() as connection:
            assert ledger_is_current(connection)
            connection.execute(
                text("INSERT INTO schema_migrations(version) VALUES ('9999_future.sql')")
            )
        verify_api_schema_startup(concurrent, expected_current=False)
        try:
            migrate(concurrent)
        except RuntimeError as exc:
            assert "not a prefix" in str(exc)
        else:
            raise AssertionError("Unknown newer migration was accepted")
        with concurrent.begin() as connection:
            assert not ledger_is_current(connection)
            connection.execute(
                text("DELETE FROM schema_migrations WHERE version='9999_future.sql'")
            )
            connection.execute(
                text("DELETE FROM schema_migrations WHERE version=:v"), {"v": migrations[0].name}
            )
        verify_api_schema_startup(concurrent, expected_current=False)
        try:
            migrate(concurrent)
        except RuntimeError as exc:
            assert "not a prefix" in str(exc)
        else:
            raise AssertionError("Noncontiguous migration history was accepted")
        rollback_target = create_engine(
            settings.database_url, connect_args={"options": f"-csearch_path={schemas[3]}"}
        )
        isolated_engines.append(rollback_target)
        verify_transactional_upgrade(rollback_target, migrations)
        identity_target = create_engine(
            settings.database_url, connect_args={"options": f"-csearch_path={schemas[4]}"}
        )
        isolated_engines.append(identity_target)
        verify_identity_and_execution_upgrade(identity_target, migrations)
        print(
            "PASS: newer and noncontiguous ledgers rejected before migration; exact compatibility required"
        )
        print("PASS: API lifespan rejects absent, pending, newer and gapped migration ledgers")
        print("PASS: competing migrators serialized; each ordered migration recorded exactly once")
        print(
            "PASS: identity schema and migration 0008 apply to a fresh schema and upgrades populated 0007 data, preserving historical ambiguous decisions and allowing an append-only follow-up."
        )
    finally:
        for isolated in isolated_engines:
            isolated.dispose()
        with engine.begin() as connection:
            for schema_name in schemas:
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))


if __name__ == "__main__":
    run()
