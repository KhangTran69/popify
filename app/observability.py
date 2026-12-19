"""Content-free Prometheus metrics for PoPify.

All values are aggregate counts or code-defined constants: no customer email,
message, path, ID, or label value derived from stored data is ever exported.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.config import settings
from app.identity import maintenance_status
from app.models import ActionExecution, Approval, Case, Delivery
from app.operations import queue_summary, workflow_activity
from app.recovery import RECOVERY_CATEGORIES, recovery_counts

PROM_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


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
    identity = maintenance_status(db)
    for state in ("disabled", "available", "paused", "unavailable"):
        snapshot.append(
            (
                "popify_identity_maintenance_state",
                float(identity["state"] == state),
                {"state": state},
            )
        )
    if identity["remaining_seconds"] is not None:
        snapshot.append(
            (
                "popify_identity_maintenance_remaining_seconds",
                float(identity["remaining_seconds"]),
                None,
            )
        )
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
    for kind in (
        "uncertain_actions",
        "started_executions",
        "inconsistent_reconciliations",
        "missing_approval_subjects",
        "missing_execution_records",
        "contradictory_execution_records",
    ):
        snapshot.append(("popify_recovery_attention_items", float(queues[kind]), {"kind": kind}))
    for item in workflow_activity(db):
        last = item["last"]
        workflow = {"workflow": str(item["number"])}
        snapshot.extend(
            [
                (
                    "popify_worker_last_completed_timestamp_seconds",
                    _epoch(item["success"].created_at) if item["success_timestamp_valid"] else 0.0,
                    workflow,
                ),
                (
                    "popify_worker_invalid_timestamp_items",
                    float(item["invalid_timestamps"]),
                    workflow,
                ),
            ]
        )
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
