"""Aggregate elapsed lifecycle evidence for explicitly disposable order and support cohorts.

Only counts and durations are returned. Automated elapsed time is not human
handling time, production reliability, or measured business value.
"""

import os
from collections import defaultdict
from statistics import median

from sqlalchemy import select

from app.config import settings
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    Order,
)
from app.services.approvals import current_approval_evidence_hash
from app.services.common import as_utc

MAX_CASES = 100
MAX_AUDIT_EVENTS = 10000


def require_synthetic_cohort(keys):
    if (
        os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1"
        or settings.llm_mode != "mock"
        or settings.allow_external_ai
        or settings.openai_api_key
        or settings.shopify_admin_token
    ):
        raise RuntimeError("Synthetic cohort evidence requires disposable mock configuration")
    if not 1 <= len(keys) <= MAX_CASES or len(set(keys)) != len(keys):
        raise ValueError("Require a bounded explicit cohort with unique keys")


def chronological(*values):
    return all(value is not None for value in values) and all(
        start <= end for start, end in zip(values, values[1:], strict=False)
    )


def summarize_synthetic_support(db, case_keys):
    require_synthetic_cohort(case_keys)
    cases = db.execute(select(Case.id, Case.status).where(Case.request_key.in_(case_keys))).all()
    if len(cases) != len(case_keys):
        raise ValueError("Synthetic cohort is incomplete")
    return summarize_review_lifecycle(db, cases, subject_type="case", action="send_reply")


def summarize_synthetic_orders(db, delivery_keys):
    """Use explicit initial order receipts, not order timestamps or a broad database scan."""
    require_synthetic_cohort(delivery_keys)
    deliveries = db.scalars(select(Delivery).where(Delivery.webhook_id.in_(delivery_keys))).all()
    if len(deliveries) != len(delivery_keys):
        raise ValueError("Synthetic cohort is incomplete")
    receipt_outcomes = dict.fromkeys(("processed", "incomplete", "inconsistent"), 0)
    records = []
    source_times = {}
    for delivery in deliveries:
        if delivery.status != "processed":
            receipt_outcomes["incomplete"] += 1
            continue
        events = db.scalars(
            select(Audit)
            .where(
                Audit.entity_type == "delivery",
                Audit.entity_id == delivery.id,
                Audit.event.in_(("delivery_received", "delivery_processed")),
            )
            .limit(3)
        ).all()
        received = [item for item in events if item.event == "delivery_received"]
        processed = [item for item in events if item.event == "delivery_processed"]
        if len(received) != 1 or len(processed) != 1 or delivery.topic != "orders/create":
            receipt_outcomes["inconsistent"] += 1
            continue
        order_id = processed[0].details.get("order_id")
        order = db.get(Order, order_id) if type(order_id) is int else None
        external_id = delivery.payload.get("id") or delivery.payload.get("order_id")
        if not order or (
            order.shop_domain != delivery.shop_domain or order.external_id != str(external_id)
        ):
            receipt_outcomes["inconsistent"] += 1
            continue
        created = db.scalars(
            select(Audit)
            .where(
                Audit.entity_type == "order",
                Audit.entity_id == order.id,
                Audit.event == "order_created",
                Audit.correlation_id == delivery.webhook_id,
            )
            .limit(2)
        ).all()
        start = as_utc(received[0].created_at)
        end = as_utc(processed[0].created_at)
        if (
            len(created) != 1
            or not delivery.processed_at
            or not chronological(start, as_utc(created[0].created_at), end)
            or not chronological(as_utc(delivery.received_at), as_utc(delivery.processed_at), end)
            or received[0].correlation_id != delivery.webhook_id
            or processed[0].correlation_id != delivery.webhook_id
        ):
            receipt_outcomes["inconsistent"] += 1
            continue
        if order.id in source_times:
            raise ValueError("Synthetic order cohort must use unique initial order receipts")
        records.append(order)
        source_times[order.id] = (start, end)
        receipt_outcomes["processed"] += 1
    report = summarize_review_lifecycle(
        db,
        records,
        subject_type="order",
        action="review_delayed_order",
        source_times=source_times,
    )
    report["delivery_receipts"] = len(deliveries)
    report["receipt_outcomes"] = receipt_outcomes
    report["case_outcomes"]["incomplete"] += receipt_outcomes["incomplete"]
    report["case_outcomes"]["inconsistent"] += receipt_outcomes["inconsistent"]
    return report


def summarize_review_lifecycle(db, cases, *, subject_type, action, source_times=None):
    """Share outcome attribution across explicitly selected support and order reviews."""
    support = subject_type == "case"
    first_interval = "queue_to_draft" if support else "intake_to_processed"
    success_interval = "queue_to_mock_success" if support else "intake_to_mock_success"
    case_ids = [row.id for row in cases]
    approvals = db.execute(
        select(
            Approval.id,
            Approval.subject_id,
            Approval.status,
            Approval.execution_status,
            Approval.revision,
            Approval.actor,
            Approval.decision_at,
            Approval.evidence_hash,
            Approval.kind,
            Approval.subject_type,
            Approval.proposed_action,
            Approval.supporting_facts,
            Approval.attempts,
        )
        .where(
            Approval.subject_type == subject_type,
            Approval.subject_id.in_(case_ids),
            Approval.proposed_action == action,
        )
        .order_by(Approval.revision, Approval.id)
        .limit(MAX_AUDIT_EVENTS + 1)
    ).all()
    if len(approvals) > MAX_AUDIT_EVENTS:
        raise ValueError("Synthetic cohort evidence exceeds the approval bound")
    ids = [row.id for row in approvals]
    executions = {
        row.idempotency_key: row
        for row in db.execute(
            select(
                ActionExecution.id,
                ActionExecution.idempotency_key,
                ActionExecution.state,
                ActionExecution.attempts,
                ActionExecution.proposed_action,
                ActionExecution.evidence_hash,
            ).where(ActionExecution.idempotency_key.in_([f"approval:{i}" for i in ids]))
        )
    }
    reconciliation_rows = db.scalars(
        select(ExecutionReconciliation)
        .where(ExecutionReconciliation.approval_id.in_(ids))
        .order_by(ExecutionReconciliation.revision, ExecutionReconciliation.id)
        .limit(MAX_AUDIT_EVENTS + 1)
    ).all()
    if len(reconciliation_rows) > MAX_AUDIT_EVENTS:
        raise ValueError("Synthetic cohort evidence exceeds the reconciliation bound")
    reconciliations = defaultdict(list)
    for row in reconciliation_rows:
        reconciliations[row.approval_id].append(row)
    history = defaultdict(list)
    for kind, records, events in (
        ("case", case_ids if support else [], ("inquiry_queued", "draft_created")),
        (
            "approval",
            ids,
            (
                "approval_requested",
                "approval_approved",
                "approval_rejected",
                "action_execution_succeeded",
                "execution_outcome_reconciled",
            ),
        ),
    ):
        rows = db.execute(
            select(
                Audit.entity_id,
                Audit.event,
                Audit.created_at,
                Audit.actor,
                Audit.details,
                Audit.correlation_id,
            )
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
            history[kind, row.entity_id, row.event].append(row)

    def event_row(kind, record_id, name):
        values = history[kind, record_id, name]
        return values[0] if len(values) == 1 else None

    def event(kind, record_id, name):
        row = event_row(kind, record_id, name)
        return as_utc(row.created_at) if row else None

    def reconciliation_conclusion(approval, execution):
        """A conclusion is usable only with its complete linked and attributable audit chain."""
        rows = reconciliations[approval.id]
        events = history["approval", approval.id, "execution_outcome_reconciled"]
        expected = {
            "reconciled_not_executed": "confirmed_not_executed",
            "reconciled_completed": "confirmed_completed",
            "ambiguous": "still_unknown",
            "disputed": "conflicting_evidence",
        }.get(approval.execution_status)
        if not rows and not events:
            return None, approval.execution_status in (
                "reconciled_not_executed",
                "reconciled_completed",
                "disputed",
            )
        if (
            not execution
            or execution.state != "ambiguous"
            or approval.status != "approved"
            or len(rows) != len(events)
        ):
            return None, True
        previous = None
        by_revision = defaultdict(list)
        for event in events:
            if not isinstance(event.details, dict):
                return None, True
            revision = event.details.get("revision")
            if type(revision) is not int:
                return None, True
            by_revision[revision].append(event)
        for revision, row in enumerate(rows, 1):
            matching = by_revision[revision]
            details = {
                "execution_id": execution.id,
                "outcome": row.outcome,
                "asserted_outcome": row.asserted_outcome,
                "revision": revision,
                "previous_reconciliation_id": previous.id if previous else None,
                "explanation": row.explanation,
                "reference": row.reference,
                "original_execution_state": "ambiguous",
                "synthetic": row.synthetic,
            }
            if (
                row.action_execution_id != execution.id
                or row.revision != revision
                or row.previous_reconciliation_id != details["previous_reconciliation_id"]
                or len(matching) != 1
                or matching[0].actor != row.actor
                or matching[0].correlation_id != row.correlation_id
                or matching[0].details != details
                or (previous and as_utc(row.created_at) < as_utc(previous.created_at))
            ):
                return None, True
            previous = row
        if previous.outcome != expected:
            return None, True
        return previous.outcome, False

    def approval_correlation(approval):
        return (approval.supporting_facts or {}).get("correlation_id") or f"approval:{approval.id}"

    def requested_event(approval):
        requested = event_row("approval", approval.id, "approval_requested")
        if (
            requested
            and requested.correlation_id == approval_correlation(approval)
            and isinstance(requested.details, dict)
            and requested.details.get("action") == approval.proposed_action
            and requested.details.get("revision") == approval.revision
        ):
            return as_utc(requested.created_at)
        return None

    def valid_decision(approval):
        decision = event_row("approval", approval.id, f"approval_{approval.status}")
        opposite = "rejected" if approval.status == "approved" else "approved"
        execution = executions.get(f"approval:{approval.id}")
        return bool(
            decision
            and approval.actor
            and decision.actor == approval.actor
            and decision.correlation_id == approval_correlation(approval)
            and approval.decision_at
            and chronological(
                requested_event(approval), as_utc(approval.decision_at), as_utc(decision.created_at)
            )
            and not (approval.status == "rejected" and execution is not None)
            and not history["approval", approval.id, f"approval_{opposite}"]
        )

    def valid_success(approval, execution):
        result = event_row("approval", approval.id, "action_execution_succeeded")
        return bool(
            result
            and isinstance(result.details, dict)
            and result.correlation_id == approval_correlation(approval)
            and approval.evidence_hash
            and approval.evidence_hash == current_approval_evidence_hash(approval)
            and execution.evidence_hash == approval.evidence_hash
            and execution.proposed_action == approval.proposed_action
            and execution.attempts == approval.attempts
            and execution.attempts > 0
            and result.details.get("evidence_hash") == approval.evidence_hash
            and result.details.get("action") == approval.proposed_action
            and result.details.get("attempt") == execution.attempts
        )

    samples = {first_interval: [], "request_to_decision": [], success_interval: []}
    if not support:
        samples["intake_to_review_request"] = []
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
                requested_event(approval),
                event("approval", approval.id, f"approval_{approval.status}")
                if valid_decision(approval)
                else None,
            )
    for case in cases:
        if support:
            queued = event("case", case.id, "inquiry_queued")
            drafted = event("case", case.id, "draft_created")
        else:
            queued, drafted = source_times[case.id]
        observe(first_interval, queued, drafted)
        revisions = by_case[case.id]
        if not revisions:
            outcomes["incomplete"] += 1
            continue
        latest = revisions[-1]
        if not support:
            observe(
                "intake_to_review_request",
                queued,
                requested_event(revisions[0]),
            )
        persisted = [executions.get(f"approval:{row.id}") for row in revisions]
        successes = [
            (row, execution)
            for row, execution in zip(revisions, persisted, strict=True)
            if execution is not None and execution.state == "succeeded"
        ]

        assessed = [
            reconciliation_conclusion(row, execution)
            for row, execution in zip(revisions, persisted, strict=True)
        ]
        conclusions = {row.id: result[0] for row, result in zip(revisions, assessed, strict=True)}
        invalid_reconciliation = any(result[1] for result in assessed)
        uncertain = any(
            row.execution_status in ("ambiguous", "disputed")
            or (execution is not None and execution.state == "started")
            or (
                execution is not None
                and execution.state == "ambiguous"
                and conclusions.get(row.id) not in ("confirmed_not_executed", "confirmed_completed")
            )
            for row, execution in zip(revisions, persisted, strict=True)
        )
        requested = requested_event(latest)
        decision = event("approval", latest.id, f"approval_{latest.status}")
        completed = event("approval", latest.id, "action_execution_succeeded")
        earlier_completion = any(
            conclusions.get(row.id) == "confirmed_completed" for row in revisions[:-1]
        )
        rejected_with_execution = any(
            row.status == "rejected" and execution is not None
            for row, execution in zip(revisions, persisted, strict=True)
        )
        if invalid_reconciliation or rejected_with_execution:
            outcomes["inconsistent"] += 1
        elif uncertain:
            outcomes["uncertain"] += 1
        elif (
            len(successes) == 1
            and successes[0][0].id == latest.id
            and latest.status == "approved"
            and latest.execution_status == "succeeded"
            and valid_decision(latest)
            and valid_success(latest, successes[0][1])
            and (not support or case.status == "resolved_mock")
            and not earlier_completion
            and chronological(queued, drafted, requested, decision, completed)
        ):
            outcomes["mock_success"] += 1
            observe(success_interval, queued, completed)
        elif (
            successes
            or (support and case.status == "resolved_mock")
            or latest.execution_status == "succeeded"
        ):
            outcomes["inconsistent"] += 1
        elif latest.status == "rejected" and persisted[-1] is None:
            if (
                not earlier_completion
                and valid_decision(latest)
                and chronological(queued, drafted, requested, decision)
            ):
                outcomes["rejected"] += 1
            else:
                outcomes["inconsistent"] += 1
        else:
            outcomes["incomplete"] += 1
    return {
        "scope": f"synthetic disposable mock {'support' if support else 'order'} cohort",
        "cases" if support else "orders": len(cases),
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
