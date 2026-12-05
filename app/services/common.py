from datetime import UTC, datetime

from app.models import Audit, utcnow


def parse_dt(value):
    if not value:
        return utcnow()
    return as_utc(datetime.fromisoformat(value))


def as_utc(value):
    return (
        value.replace(tzinfo=UTC)
        if value.tzinfo is None
        else value.astimezone(UTC)
    )


def audit(
    db, entity_type, entity_id, event, actor="system", details=None, correlation_id=None
):
    db.add(
        Audit(
            correlation_id=correlation_id or f"{entity_type}:{entity_id}",
            entity_type=entity_type,
            entity_id=entity_id,
            event=event,
            actor=actor,
            details=details or {},
        )
    )
