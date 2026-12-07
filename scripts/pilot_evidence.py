"""Aggregate elapsed lifecycle evidence for an explicitly disposable support cohort.

Only counts and durations are returned. Automated elapsed time is not human
handling time, production reliability, or measured business value.
"""

import os
from collections import defaultdict
from statistics import median

from sqlalchemy import select

from app.config import settings
from app.models import ActionExecution, Approval, Audit, Case
from app.services.common import as_utc

MAX_CASES = 100
MAX_AUDIT_EVENTS = 10000


def summarize_synthetic_support(db, case_keys):
    if os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1" or settings.llm_mode != "mock":
        raise RuntimeError("Synthetic cohort evidence requires disposable mock configuration")
    if not 1 <= len(case_keys) <= MAX_CASES or len(set(case_keys)) != len(case_keys):
        raise ValueError("Require a bounded explicit cohort with unique keys")
    cases = db.execute(
        select(Case.id, Case.status).where(Case.request_key.in_(case_keys))
    ).all()
    if len(cases) != len(case_keys):
        raise ValueError("Synthetic cohort is incomplete")
    case_ids = [row.id for row in cases]
    approvals = db.execute(
        select(
            Approval.id,
            Approval.subject_id,
            Approval.status,
            Approval.execution_status,
            Approval.revision,
        )
        .where(
            Approval.subject_type == "case",
            Approval.subject_id.in_(case_ids),
            Approval.proposed_action == "send_reply",
        )
        .order_by(Approval.revision, Approval.id)
    ).all()
    ids = [row.id for row in approvals]
    executions = {
        row.idempotency_key: row
        for row in db.execute(
            select(
                ActionExecution.idempotency_key, ActionExecution.state, ActionExecution.attempts
            ).where(ActionExecution.idempotency_key.in_([f"approval:{i}" for i in ids]))
        )
    }
    history = defaultdict(list)
    for kind, records, events in (
        ("case", case_ids, ("inquiry_queued", "draft_created")),
        (
            "approval",
            ids,
            (
                "approval_requested",
                "approval_approved",
                "approval_rejected",
                "action_execution_succeeded",
            ),
        ),
    ):
        rows = db.execute(
            select(Audit.entity_id, Audit.event, Audit.created_at)
            .where(
                Audit.entity_type == kind,
                Audit.entity_id.in_(records),
                Audit.event.in_(events),
            )
            .limit(MAX_AUDIT_EVENTS + 1)
        ).all()
        if len(rows) > MAX_AUDIT_EVENTS:
            raise ValueError("Synthetic cohort evidence exceeds the event bound")
        for row in rows:
            history[kind, row.entity_id, row.event].append(as_utc(row.created_at))

    def event(kind, record_id, name):
        values = history[kind, record_id, name]
        return values[0] if len(values) == 1 else None

    samples = {
        "queue_to_draft": [],
        "request_to_decision": [],
        "queue_to_mock_success": [],
    }
    invalid = dict.fromkeys(samples, 0)

    def observe(name, start, end):
        if start is None or end is None or end < start:
            invalid[name] += 1
        else:
            samples[name].append((end - start).total_seconds())

    outcomes = dict.fromkeys(
        ("mock_success", "rejected", "uncertain", "incomplete", "inconsistent"), 0
    )
    by_case = defaultdict(list)
    for approval in approvals:
        by_case[approval.subject_id].append(approval)
        if approval.status in ("approved", "rejected"):
            observe(
                "request_to_decision",
                event("approval", approval.id, "approval_requested"),
                event("approval", approval.id, f"approval_{approval.status}"),
            )
    for case in cases:
        queued = event("case", case.id, "inquiry_queued")
        observe("queue_to_draft", queued, event("case", case.id, "draft_created"))
        revisions = by_case[case.id]
        if not revisions:
            outcomes["incomplete"] += 1
            continue
        latest = revisions[-1]
        persisted = [executions.get(f"approval:{row.id}") for row in revisions]
        successes = [
            (row, execution)
            for row, execution in zip(revisions, persisted, strict=True)
            if execution is not None and execution.state == "succeeded"
        ]
        uncertain = any(
            row.execution_status in ("ambiguous", "disputed")
            or (execution is not None and execution.state == "started")
            or (
                execution is not None
                and execution.state == "ambiguous"
                and row.execution_status not in ("reconciled_not_executed", "reconciled_completed")
            )
            for row, execution in zip(revisions, persisted, strict=True)
        )
        if uncertain:
            outcomes["uncertain"] += 1
        elif (
            len(successes) == 1
            and successes[0][0].id == latest.id
            and latest.status == "approved"
            and latest.execution_status == "succeeded"
            and case.status == "resolved_mock"
            and event("approval", latest.id, "approval_approved") is not None
            and event("approval", latest.id, "action_execution_succeeded") is not None
        ):
            outcomes["mock_success"] += 1
            observe(
                "queue_to_mock_success",
                queued,
                event("approval", latest.id, "action_execution_succeeded"),
            )
        elif successes or case.status == "resolved_mock" or latest.execution_status == "succeeded":
            outcomes["inconsistent"] += 1
        elif latest.status == "rejected" and persisted[-1] is None:
            if event("approval", latest.id, "approval_rejected") is not None:
                outcomes["rejected"] += 1
            else:
                outcomes["inconsistent"] += 1
        else:
            outcomes["incomplete"] += 1
    return {
        "scope": "synthetic disposable mock support cohort",
        "cases": len(cases),
        "approval_revisions": len(approvals),
        "persisted_execution_attempts": sum(row.attempts for row in executions.values()),
        "case_outcomes": outcomes,
        "durations_seconds": {
            name: {
                "samples": len(values),
                "missing_or_invalid": invalid[name],
                "median": round(median(values), 3) if values else None,
            }
            for name, values in samples.items()
        },
        "active_human_handling_time": "not measured",
        "merchant_baseline": "not measured",
    }
