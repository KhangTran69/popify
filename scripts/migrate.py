"""Apply ordered PostgreSQL migrations atomically, serialized across API startups."""

from sqlalchemy import text

from app.db import engine
from app.schema import pending_migrations


def migrate(target=engine):
    if target.dialect.name != "postgresql":
        raise RuntimeError("Production migrations require PostgreSQL.")
    applied = []
    with target.begin() as connection:
        # Startup must fail cleanly rather than wait indefinitely for a competing migrator.
        connection.execute(text("SET LOCAL lock_timeout = '3s'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(607291042)"))
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version VARCHAR(120) PRIMARY KEY, applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now())"
            )
        )
        # Reject newer/foreign versions and noncontiguous history before any SQL.
        for migration in pending_migrations(connection):
            version = migration.name
            for statement in migration.read_text().split(";"):
                if statement.strip():
                    connection.exec_driver_sql(statement)
            connection.execute(
                text("INSERT INTO schema_migrations(version) VALUES (:version)"),
                {"version": version},
            )
            applied.append(version)
    # Report success only after the transaction (including its ledger) committed.
    for version in applied:
        print(f"Applied {version}")


if __name__ == "__main__":
    migrate()
