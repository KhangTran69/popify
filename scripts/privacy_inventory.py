"""Read-only retention inventory: counts and ages, never customer content."""

import argparse
import json
from datetime import timedelta

from sqlalchemy import bindparam, func, select, text

from app.db import SessionLocal, configure_monitor_transaction
from app.identity import purge_expired_identity
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    OperatorAccount,
    Order,
    utcnow,
)
from app.privacy import ORDER_FIELDS


def payload_shape_inventory(db):
    """Count historical payload shapes in SQL without fetching fields or values."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        kind = "json_typeof(payload)"
        keys = (
            "json_object_keys(CASE WHEN json_typeof(payload) = 'object' "
            "THEN payload ELSE CAST('{}' AS JSON) END) AS field(field_name)"
        )
        key = "field.field_name"
    elif dialect == "sqlite":
        kind = "json_type(payload)"
        keys = "json_each(CASE WHEN json_type(payload) = 'object' THEN payload ELSE '{}' END) AS field"
        key = "field.key"
    else:
        raise RuntimeError("Unsupported database for payload inventory")

    result = {}
    # SQL identifiers are fixed here; allowlist values are bound, never interpolated.
    for table in ("deliveries", "orders"):
        statement = text(f"""
            SELECT count(*) FILTER (WHERE COALESCE({kind}, 'null') <> 'object'),
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM {keys} WHERE {key} NOT IN :allowed
                   ))
            FROM {table}
        """).bindparams(bindparam("allowed", expanding=True))
        non_object, extra = db.execute(statement, {"allowed": sorted(ORDER_FIELDS)}).one()
        result[table] = {
            "non_object_payloads": non_object,
            "payloads_with_extra_fields": extra,
        }
    return result


def inventory(db, days):
    observed_at = utcnow()
    cutoff = observed_at - timedelta(days=days)
    result = {"older_than_days": days, "records": {}}
    for name, model, timestamp in [
        ("deliveries", Delivery, Delivery.received_at),
        ("orders", Order, Order.created_at),
        ("support_cases", Case, Case.created_at),
        ("approval_snapshots", Approval, Approval.created_at),
        ("audit_events", Audit, Audit.created_at),
        ("action_executions", ActionExecution, ActionExecution.created_at),
        ("execution_reconciliations", ExecutionReconciliation, ExecutionReconciliation.created_at),
    ]:
        total, old = db.execute(
            select(func.count(), func.count().filter(timestamp < cutoff)).select_from(model)
        ).one()
        result["records"][name] = {"total": total, "older_than_threshold": old}
    result["orders_with_email"] = db.scalar(
        select(func.count()).select_from(Order).where(Order.email.is_not(None))
    )
    result["support_cases_with_email"] = db.scalar(
        select(func.count()).select_from(Case).where(Case.customer_email.is_not(None))
    )
    result["payload_shapes"] = payload_shape_inventory(db)
    result["authentication_artifacts"] = purge_expired_identity(db, now=observed_at)
    result["operator_accounts"] = db.scalar(select(func.count()).select_from(OperatorAccount))
    result["note"] = (
        "Counts are not a deletion recommendation; approval evidence, replay requirements and legal retention must be reviewed."
    )
    return result


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-than-days", type=int, required=True)
    args = parser.parse_args()
    if not 1 <= args.older_than_days <= 36500:
        parser.error("Threshold must be between 1 and 36500 days.")
    with SessionLocal() as db:
        configure_monitor_transaction(db)
        print(json.dumps(inventory(db, args.older_than_days), indent=2))


if __name__ == "__main__":
    run()
