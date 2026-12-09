"""Exercise real audit checkpoints inside the disposable migration schema."""

import secrets

from sqlalchemy import text

from scripts.audit_checkpoint import capture, compare


def append(connection, correlation):
    return connection.execute(
        text("""
            INSERT INTO audit_events
              (correlation_id, entity_type, entity_id, event, actor, details, created_at)
            VALUES (:correlation, 'verification', 1, 'checkpoint', 'verifier', '{}', now())
            RETURNING id
            """),
        {"correlation": correlation},
    ).scalar_one()


def verify_audit_checkpoint(target):
    key = secrets.token_bytes(32)
    with target.begin() as delayed:
        low_id = append(delayed, "synthetic-delayed-audit")
        with target.begin() as committed:
            high_id = append(committed, "synthetic-committed-audit")
        assert low_id < high_id
        before = capture(target, key)
    after = capture(target, key)
    report = compare(key, before, after)
    assert report["status"] == "verified" and report["additional_rows"] == 1

    # The owner can bypass table guards; use only the disposable schema and
    # only this synthetic row. Restore the original actor in finally.
    def set_actor(actor):
        with target.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE audit_events DISABLE TRIGGER audit_events_append_only"
            )
            connection.execute(
                text("UPDATE audit_events SET actor = :actor WHERE id = :id"),
                {"id": high_id, "actor": actor},
            )
            connection.exec_driver_sql(
                "ALTER TABLE audit_events ENABLE ALWAYS TRIGGER audit_events_append_only"
            )

    try:
        set_actor("synthetic-tamper")
        changed = compare(key, after, capture(target, key))
        assert changed["status"] == "inconsistent" and changed["changed_rows"] == 1
    finally:
        set_actor("verifier")
    assert compare(key, after, capture(target, key))["status"] == "verified"
    print("PASS: keyed audit checkpoint handles late commits and detects altered evidence.")
