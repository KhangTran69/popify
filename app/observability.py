"""Content-free Prometheus metrics for PoPify.

All values are aggregate counts or code-defined constants: no customer email,
message, path, ID, or label value derived from stored data is ever exported.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.config import settings
from app.models import ActionExecution, Approval, Audit, Case, Delivery
from app.operations import queue_summary, workflow_activity
from app.recovery import RECOVERY_CATEGORIES, recovery_counts

PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_WORKFLOW_EVENT = "work_completed"
_WORKFLOW_NUMBERS = ("1", "2", "3")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _line(name: str, value: float, labels: dict[str, str] | None = None) -> str:
    if labels:
        rendered = ",".join(
            f'{key}="{_escape(label_value)}"' for key, label_value in labels.items()
        )
        return f"{name}{{{rendered}}} {value}"
    return f"{name} {value}"


def _epoch(value: datetime) -> float:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.timestamp()


def metrics_snapshot(db) -> list[tuple[str, float, dict[str, str] | None]]:
    pending = (
        db.scalar(select(func.count()).select_from(Approval).where(Approval.status == "pending"))
        or 0
    )
    open_exceptions = (
        db.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.kind == "exception",
                Approval.execution_status.in_(["queued", "retryable"]),
            )
        )
        or 0
    )
    queued_deliveries = (
        db.scalar(
            select(func.count())
            .select_from(Delivery)
            .where(Delivery.status.in_(["received", "failed"]))
        )
        or 0
    )
    queued_cases = (
        db.scalar(
            select(func.count()).select_from(Case).where(Case.status.in_(["queued", "failed"]))
        )
        or 0
    )
    completed_actions = (
        db.scalar(
            select(func.count())
            .select_from(ActionExecution)
            .where(ActionExecution.state == "succeeded")
        )
        or 0
    )
    snapshot: list[tuple[str, float, dict[str, str] | None]] = [
        ("popify_pending_approvals", float(pending), None),
        ("popify_open_exceptions", float(open_exceptions), None),
        ("popify_queued_deliveries", float(queued_deliveries), None),
        ("popify_queued_cases", float(queued_cases), None),
        ("popify_actions_completed_total", float(completed_actions), None),
    ]
    queues = queue_summary(db)
    for queue in ("orders", "support", "actions"):
        summary = queues[queue]
        snapshot.extend(
            [
                ("popify_queue_due_items", float(summary["due"]), {"queue": queue}),
                ("popify_queue_exhausted_items", float(summary["exhausted"]), {"queue": queue}),
                (
                    "popify_queue_invalid_timestamp_items",
                    float(summary["invalid_timestamps"]),
                    {"queue": queue},
                ),
                (
                    "popify_queue_oldest_due_seconds",
                    float(summary["oldest_due_seconds"] or 0),
                    {"queue": queue},
                ),
            ]
        )
    review = queues["pending_review"]
    oldest_review = review["oldest_seconds"]
    snapshot.extend(
        [
            (
                "popify_human_review_invalid_timestamp_items",
                float(review["invalid_timestamps"]),
                None,
            ),
            (
                "popify_human_review_overdue",
                float(
                    oldest_review is not None
                    and oldest_review >= settings.human_review_alert_seconds
                ),
                None,
            ),
        ]
    )
    for kind in ("uncertain_actions", "started_executions", "inconsistent_reconciliations"):
        snapshot.append(("popify_recovery_attention_items", float(queues[kind]), {"kind": kind}))
    for item in workflow_activity(db):
        last = item["last"]
        for state, active in (
            ("stale", not item["recent"]),
            ("failed", item["recent"] and last.event == "work_failed"),
        ):
            snapshot.append(
                (
                    "popify_worker_attention",
                    float(active and not settings.preview_mode),
                    {"workflow": str(item["number"]), "state": state},
                )
            )
    counts = recovery_counts(db)
    for category in RECOVERY_CATEGORIES:
        snapshot.append(("popify_recovery_items", float(counts[category]), {"category": category}))
    for workflow in _WORKFLOW_NUMBERS:
        last = db.scalar(
            select(func.max(Audit.created_at)).where(
                Audit.entity_type == "workflow",
                Audit.entity_id == int(workflow),
                Audit.event == _WORKFLOW_EVENT,
            )
        )
        snapshot.append(
            (
                "popify_worker_last_completed_timestamp_seconds",
                _epoch(last) if last is not None else 0.0,
                {"workflow": workflow},
            )
        )
    return snapshot


def render_metrics(db) -> str:
    lines: list[str] = []
    seen: set[str] = set()
    for name, value, labels in metrics_snapshot(db):
        if name not in seen:
            lines.append(f"# TYPE {name} gauge")
            seen.add(name)
        lines.append(_line(name, value, labels))
    return "\n".join(lines) + "\n"
