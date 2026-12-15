"""Operator console pages: dashboard, queues, records and decisions."""

import uuid
from math import ceil
from typing import Any
from typing import cast as type_cast
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Form,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import String, cast, func, literal, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import bound_transaction_lock_wait, get_db
from app.dispatch import notify
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    Order,
    utcnow,
)
from app.operations import workflow_activity
from app.outcome import own_execution_conflict, own_missing_execution, prior_missing_execution
from app.presentation import record_navigation, retry_guidance
from app.preview_scenarios import (
    execute_preview_approval,
    load_preview_scenario,
    preview_scenario_contains,
)
from app.privacy import valid_text_fields
from app.reconciliation_guard import valid_confirmation
from app.record_journey import load_record_journey, record_guidance
from app.recovery import RECOVERY_CATEGORIES, recovery_counts, recovery_page, recovery_union
from app.routes.deps import (
    admin_operator,
    csrf,
    operator,
    review_operator,
    support_operator,
    verify_csrf,
    verify_mutation_actor,
)
from app.services import (
    ACTION_CONTRACTS,
    ApprovalEvidenceStale,
    SupportRequestKeyConflict,
    approval_freshness_comparison,
    approval_freshness_differences,
    as_utc,
    audit,
    decide_approval,
    execution_reconciliation_history,
    prior_terminal_execution,
    queue_approval_retry,
    queue_support,
    reconcile_approval_execution,
    refresh_approval,
)
from app.services.approvals import pending_order_link_candidate, verified_linked_order
from app.services.reconciliation import reconciliation_field_errors
from app.services.support import prepare_separate_support_key
from app.store_scope import approval_scope_blocked, case_scope_allowed, case_scope_condition
from app.templating import templates

router = APIRouter()


def delivery_source_conflict():
    return (
        select(Audit.id)
        .where(
            Audit.entity_type == "delivery",
            Audit.entity_id == Delivery.id,
            Audit.event == "source_timestamp_conflict",
        )
        .exists()
    )


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, actor=Depends(operator), db: Session = Depends(get_db)):
    def count(model, *conditions):
        return db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0

    now = utcnow()
    recovery = recovery_counts(db, now)
    counts = {
        "orders": count(Order),
        "duplicates": count(Audit, Audit.event == "duplicate_delivery_ignored"),
        "source_conflicts": count(Delivery, delivery_source_conflict()),
        "exceptions": count(Approval, Approval.kind == "exception", Approval.status == "pending"),
        "approvals": count(Approval, Approval.status == "pending"),
        "success": db.scalar(
            select(func.count())
            .select_from(ActionExecution)
            .join(
                Approval,
                ActionExecution.idempotency_key == literal("approval:") + cast(Approval.id, String),
            )
            .where(
                ActionExecution.state == "succeeded",
                Approval.status == "approved",
                Approval.execution_status == "succeeded",
            )
        )
        or 0,
        "failures": recovery["total"] - recovery["pending"],
        "queued": count(Delivery, Delivery.status == "received")
        + count(Case, Case.status == "queued")
        + count(Approval, Approval.execution_status == "queued"),
    }
    counts["due_retries"] = (
        count(
            Delivery,
            Delivery.status.in_(["failed", "received"]),
            Delivery.attempts > 0,
            Delivery.next_attempt_at <= now,
        )
        + count(
            Case,
            Case.status.in_(["failed", "queued"]),
            Case.attempts > 0,
            Case.next_attempt_at <= now,
        )
        + count(
            Approval,
            Approval.execution_status.in_(["retryable", "queued"]),
            Approval.attempts > 0,
            Approval.next_attempt_at <= now,
        )
    )
    counts["exhausted"] = (
        count(Delivery, Delivery.status == "exhausted")
        + count(Case, Case.status == "exhausted")
        + count(Approval, Approval.execution_status == "exhausted")
    )
    counts["exhausted_actions"] = count(
        Approval,
        Approval.replacement_approval_id.is_(None),
        Approval.execution_status == "exhausted",
    )
    counts["needs_operator"] = (
        count(
            Approval,
            Approval.replacement_approval_id.is_(None),
            Approval.execution_status.in_(
                ["exhausted", "ambiguous", "evidence_changed", "invalid_action"]
            ),
        )
        + count(Delivery, Delivery.status == "exhausted")
        + count(Case, Case.status == "exhausted")
    )
    counts["approval_recovery"] = count(
        Approval,
        Approval.replacement_approval_id.is_(None),
        Approval.execution_status.in_(
            ["failed", "retryable", "exhausted", "ambiguous", "evidence_changed", "invalid_action"]
        ),
    )
    counts["case_recovery"] = count(Case, Case.status.in_(["failed", "exhausted"]))
    counts["delivery_recovery"] = count(Delivery, Delivery.status.in_(["failed", "exhausted"]))
    counts["pending_decisions"] = recovery["pending"]
    counts["scheduled_actions"] = recovery["waiting"]
    counts["eligible_actions"] = recovery["eligible"]
    counts["stale_actions"] = recovery["stale"]
    counts["uncertain_actions"] = recovery["uncertain"]
    counts["recovery"] = recovery
    oldest = min(
        (
            as_utc(value)
            for value in (
                db.scalar(
                    select(func.min(Delivery.received_at)).where(Delivery.status == "received")
                ),
                db.scalar(select(func.min(Case.created_at)).where(Case.status == "queued")),
            )
            if value is not None
        ),
        default=None,
    )
    counts["oldest_queue_minutes"] = (
        max(0, int((now - oldest).total_seconds() // 60)) if oldest else None
    )
    done = db.execute(
        select(Delivery.received_at, Delivery.processed_at)
        .where(Delivery.processed_at.is_not(None))
        .order_by(Delivery.id.desc())
        .limit(500)
    ).all()
    counts["avg_seconds"] = (
        round(
            sum((as_utc(end) - as_utc(start)).total_seconds() for start, end in done) / len(done),
            2,
        )
        if done
        else None
    )
    counts["sample"] = len(done)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "counts": counts,
            "orders": db.scalars(select(Order).order_by(Order.id.desc()).limit(5)).all(),
            "approvals": db.scalars(
                select(Approval)
                .where(Approval.status == "pending")
                .order_by(Approval.created_at)
                .limit(5)
            ).all(),
            "activity": workflow_activity(db),
            "title": "Overview",
        },
    )


@router.get("/recovery", response_class=HTMLResponse)
def recovery_workspace(
    request: Request,
    category: str = Query("", max_length=30),
    q: str = Query("", max_length=150),
    page: int = Query(1, ge=1),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    if not valid_text_fields(q, category):
        raise HTTPException(422, "Invalid recovery search fields")
    if category and category not in RECOVERY_CATEGORIES:
        raise HTTPException(422, "Unknown recovery category")
    rows, total, page, pages = recovery_page(db, category, q, page)
    counts = recovery_counts(db)
    params = {"category": category, "q": q}
    return templates.TemplateResponse(
        request,
        "recovery.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Recovery workspace",
            "rows": rows,
            "counts": counts,
            "categories": RECOVERY_CATEGORIES,
            "category": category,
            "q": q,
            "page": page,
            "pages": pages,
            "total": total,
            "previous": "?" + urlencode({**params, "page": page - 1}),
            "next": "?" + urlencode({**params, "page": page + 1}),
            "record_query": urlencode(
                {"from_queue": "recovery", "q": q, "status": category, "page": page}
            ),
        },
    )


@router.get("/queues/{section}", response_class=HTMLResponse)
def queue_page(
    section: str,
    request: Request,
    q: str = Query("", max_length=150),
    status: str = Query("", max_length=40),
    page: int = Query(1, ge=1),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    configs = {
        "orders": (
            Order,
            Order.fulfillment_status,
            [Order.order_number, Order.external_id, Order.email],
            ["unfulfilled", "fulfilled", "partial"],
        ),
        "cases": (
            Case,
            Case.status,
            [cast(Case.id, String), Case.customer_email, Case.category, Case.order_ref],
            [
                "queued",
                "needs_review",
                "resolved_mock",
                "failed",
                "exhausted",
                "recovery",
                "scheduled",
                "eligible",
            ],
        ),
        "approvals": (
            Approval,
            Approval.status,
            [cast(Approval.id, String), Approval.proposed_action, Approval.kind],
            ["pending", "approved", "rejected"],
        ),
        "failures": (
            Approval,
            Approval.execution_status,
            [
                cast(Approval.id, String),
                Approval.proposed_action,
                Approval.failure_detail,
            ],
            [
                "failed",
                "retryable",
                "exhausted",
                "ambiguous",
                "evidence_changed",
                "invalid_action",
                "queued",
                "started",
                "disputed",
                "blocked_prior_outcome",
                "reconciled_not_executed",
                "superseded",
                "scheduled",
                "eligible",
                "stale",
                "uncertain",
                "blocked",
            ],
        ),
        "deliveries": (
            Delivery,
            Delivery.status,
            [Delivery.webhook_id, Delivery.error],
            [
                "received",
                "processed",
                "failed",
                "exhausted",
                "recovery",
                "scheduled",
                "eligible",
                "source_conflict",
            ],
        ),
    }
    if section not in configs:
        raise HTTPException(404, "Queue not found")
    if not valid_text_fields(q, status):
        raise HTTPException(422, "Invalid queue search fields")
    model, state, fields, options = configs[section]
    # Dynamic model/state pairs defeat static typing; the section whitelist
    # above guarantees each access below matches the configured model.
    conditions: list[Any] = []
    now = utcnow()
    recovery_view = None
    if section == "failures":
        recovery_view = recovery_union(now)
        conditions.extend(
            [
                recovery_view.c.source == "approval",
                recovery_view.c.record_id == Approval.id,
                recovery_view.c.category != "pending",
            ]
        )
    if q:
        conditions.append(
            or_(
                *[
                    field.ilike(
                        "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                        escape="\\",
                    )
                    # Section whitelist pairs fields with the model above.
                    for field in fields  # type: ignore[attr-defined]
                ]
            )
        )
    if recovery_view is not None and status:
        if status in ("scheduled", "eligible", "stale", "uncertain", "blocked"):
            conditions.append(
                recovery_view.c.category == ("waiting" if status == "scheduled" else status)
            )
        else:
            conditions.append(recovery_view.c.raw_state == status)
    elif status == "source_conflict" and section == "deliveries":
        conditions.append(delivery_source_conflict())
    elif status == "recovery" and section in ("cases", "deliveries"):
        conditions.append(
            or_(
                state.in_(["failed", "exhausted"]),
                state.in_(["queued", "received"]) & (type_cast(Any, model).attempts > 0),
            )
        )
    elif status == "scheduled" and section in ("cases", "deliveries"):
        conditions.extend(
            [
                state.in_(["failed", "queued", "received"]),
                type_cast(Any, model).next_attempt_at > now,
            ]
        )
    elif status == "eligible" and section in ("cases", "deliveries"):
        conditions.extend(
            [
                state.in_(["failed", "queued", "received"]),
                or_(
                    type_cast(Any, model).next_attempt_at.is_(None),
                    type_cast(Any, model).next_attempt_at <= now,
                ),
            ]
        )
    elif status:
        conditions.append(state == status)
    total = db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    pages = max(1, ceil(total / 12))
    page = min(page, pages)
    query = select(model)
    query = (
        query.where(*conditions)
        .order_by(model.id.desc())  # type: ignore[attr-defined]
        .offset((page - 1) * 12)
        .limit(12)
    )
    recovery_states: dict[int, str] = {}
    if recovery_view is not None:
        recovered = db.execute(query.add_columns(recovery_view.c.raw_state)).all()
        rows = [row[0] for row in recovered]
        recovery_states = {row[0].id: row[1] for row in recovered}
    else:
        rows = list(db.scalars(query))
    # The queue is bounded to twelve records. Use the same identity rule as
    # approval freshness, rather than treating a historical FK as a match.
    current_orders = (
        {row.id: verified_linked_order(db, row) for row in rows if row.order_id}
        if section == "cases"
        else {}
    )
    return templates.TemplateResponse(
        request,
        "queue.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "section": section,
            "title": {
                "cases": "Support cases",
                "failures": "Action recovery",
                "deliveries": "Delivery queue",
            }.get(section, section.title()),
            "rows": rows,
            "recovery_states": recovery_states,
            "current_orders": current_orders,
            "q": q,
            "status": status,
            "options": options,
            "page": page,
            "pages": pages,
            "total": total,
            "record_query": urlencode(
                {"from_queue": section, "q": q, "status": status, "page": page}
            ),
            "previous": "?" + urlencode({"q": q, "status": status, "page": page - 1}),
            "next": "?" + urlencode({"q": q, "status": status, "page": page + 1}),
        },
    )


def detail_response(
    kind,
    record_id,
    request,
    actor,
    db,
    status_code=200,
    decision_error=None,
    reconciliation_form=None,
):
    model = {"order": Order, "case": Case, "approval": Approval, "delivery": Delivery}[kind]
    entity = db.get(model, record_id)
    if not entity:
        raise HTTPException(404, "Record not found")
    title = f"Order {entity.order_number}" if kind == "order" else f"{kind.title()} #{entity.id}"
    detail_query, back_url = record_navigation(request.query_params, kind)
    scenario_context = request.query_params.get("from_scenario", "")
    scenario_id = None
    if scenario_context:
        if preview_scenario_contains(db, scenario_context, kind, record_id):
            scenario_id = int(scenario_context)
        else:
            detail_query, back_url = record_navigation(
                {
                    key: value
                    for key, value in request.query_params.items()
                    if key != "from_scenario"
                },
                kind,
            )
    try:
        journey_page = max(1, int(request.query_params.get("journey_page", "1")))
    except ValueError:
        journey_page = 1
    try:
        related_page = max(1, int(request.query_params.get("related_page", "1")))
    except ValueError:
        related_page = 1
    journey = load_record_journey(
        db,
        kind,
        entity,
        query=detail_query,
        page=journey_page,
        related_page=related_page,
    )
    related = journey["related"]
    subject = None
    current_order = verified_linked_order(db, entity) if kind == "case" else None
    case_order_invalid = bool(kind == "case" and entity.order_id and current_order is None)
    freshness_differences = []
    approval_history = []
    approval_history_total = 0
    approval_history_page = 1
    approval_history_pages = 1
    latest_approval = None
    approval_revision_rows = []
    prior_approval = None
    prior_blocking_approval = None
    prior_blocking_execution = None
    missing_own_execution = False
    conflicting_own_execution = False
    refresh_blocked_by_execution = False
    reconciliation = None
    previous_reconciliation = None
    reconciliation_history = []
    reconciliation_history_total = 0
    reconciliation_history_page = 1
    reconciliation_history_pages = 1
    reconciliation_page_url = ""
    ambiguous_execution = None
    own_action_execution = None
    reconciliation_valid = True
    if kind == "approval":
        subject = db.get(Order if entity.subject_type == "order" else Case, entity.subject_id)
        current_order = (
            subject
            if entity.subject_type == "order"
            else verified_linked_order(db, subject)
            if subject
            else None
        )
        case_order_invalid = bool(
            entity.subject_type == "case" and subject and subject.order_id and current_order is None
        )
        freshness_differences = approval_freshness_differences(db, entity)
        prior_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{entity.id}"
            )
        )
        own_action_execution = prior_execution
        reconciliation_valid = valid_confirmation(db, entity)
        if prior_execution and prior_execution.state == "ambiguous":
            ambiguous_execution = prior_execution
            try:
                reconciliation_history_page = int(
                    request.query_params.get("reconciliation_page", "1")
                )
            except ValueError:
                reconciliation_history_page = 1
            (
                reconciliation_history,
                reconciliation_history_total,
                reconciliation_history_page,
                reconciliation_history_pages,
            ) = execution_reconciliation_history(
                db, prior_execution.id, reconciliation_history_page
            )
            reconciliation = db.scalar(
                select(ExecutionReconciliation)
                .where(ExecutionReconciliation.action_execution_id == prior_execution.id)
                .order_by(
                    ExecutionReconciliation.revision.desc(), ExecutionReconciliation.id.desc()
                )
                .limit(1)
            )
            if reconciliation_history_pages > 1:
                page_params = {"reconciliation_page": reconciliation_history_page}
                separator = "&" if detail_query else "?"
                reconciliation_page_url = detail_query + separator + urlencode(page_params)
            if reconciliation and reconciliation.previous_reconciliation_id:
                previous_reconciliation = db.get(
                    ExecutionReconciliation, reconciliation.previous_reconciliation_id
                )
        missing_own_execution = own_missing_execution(db, entity)
        conflicting_own_execution = own_execution_conflict(db, entity)
        prior_blocking_execution = prior_terminal_execution(db, entity)
        if prior_blocking_execution:
            blocker_key = prior_blocking_execution.idempotency_key
            if (
                blocker_key.startswith("approval:")
                and blocker_key.removeprefix("approval:").isdigit()
            ):
                prior_blocking_approval = db.get(
                    Approval, int(blocker_key.removeprefix("approval:"))
                )
        if not prior_blocking_execution:
            prior_blocking_approval = prior_missing_execution(db, entity)
        refresh_blocked_by_execution = bool(
            prior_execution
            and prior_execution.state in ("started", "succeeded", "ambiguous")
            and not (reconciliation_valid and entity.execution_status == "reconciled_not_executed")
        )
        refresh_blocked_by_execution = (
            refresh_blocked_by_execution
            or bool(prior_blocking_execution or prior_blocking_approval)
            or missing_own_execution
            or conflicting_own_execution
            or not reconciliation_valid
        )
        approval_history_total = (
            db.scalar(
                select(func.count())
                .select_from(Approval)
                .where(
                    Approval.subject_type == entity.subject_type,
                    Approval.subject_id == entity.subject_id,
                    Approval.id != entity.id,
                )
            )
            or 0
        )
        approval_history_pages = max(1, (approval_history_total + 19) // 20)
        try:
            approval_history_page = max(1, int(request.query_params.get("revision_page", "1")))
        except ValueError:
            approval_history_page = 1
        approval_history_page = min(approval_history_page, approval_history_pages)
        approval_history = db.scalars(
            select(Approval)
            .where(
                Approval.subject_type == entity.subject_type,
                Approval.subject_id == entity.subject_id,
                Approval.id != entity.id,
            )
            .order_by(Approval.revision.desc(), Approval.id.desc())
            .offset((approval_history_page - 1) * 20)
            .limit(20)
        ).all()
        latest_approval = db.scalar(
            select(Approval)
            .where(
                Approval.subject_type == entity.subject_type,
                Approval.subject_id == entity.subject_id,
                Approval.replacement_approval_id.is_(None),
            )
            .order_by(Approval.revision.desc(), Approval.id.desc())
            .limit(1)
        )
        if latest_approval and latest_approval.id not in {
            entity.id,
            *(item.id for item in approval_history),
        }:
            approval_history.append(latest_approval)
        prior_approval = db.scalar(
            select(Approval).where(Approval.replacement_approval_id == entity.id)
        )
        revisions = sorted([entity, *approval_history], key=lambda item: (item.revision, item.id))
        replacement_events = db.scalars(
            select(Audit)
            .where(
                Audit.entity_type == "approval",
                Audit.entity_id.in_([item.id for item in revisions]),
                Audit.event == "approval_replaced_with_fresh_evidence",
            )
            .order_by(Audit.id.desc())
        ).all()
        events_by_approval: dict[int, Audit] = {}
        for event in replacement_events:
            events_by_approval.setdefault(event.entity_id, event)
        prior_revisions = db.scalars(
            select(Approval).where(
                Approval.replacement_approval_id.in_([item.id for item in revisions])
            )
        ).all()
        prior_by_new_revision = {item.replacement_approval_id: item.id for item in prior_revisions}
        approval_revision_rows = [
            {
                "approval": revision,
                "replacement_event": events_by_approval.get(revision.id),
                "replaced_from": prior_by_new_revision.get(revision.id),
            }
            for revision in revisions
        ]
    scope_blocked = False
    if kind == "case":
        scope_blocked = not case_scope_allowed(db, entity.id)
    elif kind in ("delivery", "order"):
        scope_blocked = bool(
            settings.shopify_store_domain and entity.shop_domain != settings.shopify_store_domain
        )
    elif kind == "approval":
        scope_blocked = bool(
            db.scalar(select(approval_scope_blocked()).where(Approval.id == entity.id))
        )
    refresh_supported = bool(
        not scope_blocked
        and kind == "approval"
        and (entity.kind, entity.subject_type, entity.proposed_action) in ACTION_CONTRACTS
        and not refresh_blocked_by_execution
    )
    order_link_candidate = (
        pending_order_link_candidate(db, entity)
        if refresh_supported and request.state.operator_role in ("admin", "reviewer")
        else None
    )
    preview_run_due = bool(
        not scope_blocked
        and kind == "approval"
        and entity.execution_status in ("queued", "retryable")
        and not (own_action_execution and own_action_execution.state == "started")
        and (not entity.next_attempt_at or as_utc(entity.next_attempt_at) <= utcnow())
    )
    guidance = record_guidance(
        kind,
        entity,
        freshness_differences=freshness_differences,
        reconciliation=reconciliation,
        now=utcnow(),
        detail_query=detail_query,
        blocking_approval=prior_blocking_approval,
        blocking_execution=prior_blocking_execution if kind == "approval" else None,
        missing_own_execution=missing_own_execution or conflicting_own_execution,
        refresh_supported=refresh_supported,
        refresh_blocked=refresh_blocked_by_execution,
        related_total=journey["related_total"],
        action_execution=own_action_execution,
        reconciliation_valid=reconciliation_valid,
        preview_mode=settings.preview_mode,
        retry_due=preview_run_due,
        scope_blocked=scope_blocked,
    )
    if reconciliation_form is not None:
        current_revision = reconciliation.revision if reconciliation else 0
        if (
            not ambiguous_execution
            or entity.status != "approved"
            or entity.execution_status
            not in ("ambiguous", "disputed", "reconciled_completed", "reconciled_not_executed")
            or reconciliation_form["observed_revision"] != current_revision
        ):
            reconciliation_form = {
                "errors": {},
                "values": {},
                "changed": True,
            }
    return templates.TemplateResponse(
        request,
        "detail.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": title,
            "entity": entity,
            "kind": kind,
            "journey_events": journey["events"],
            "journey_total": journey["total"],
            "journey_page": journey["page"],
            "journey_pages": journey["pages"],
            "related": related,
            "related_total": journey["related_total"],
            "related_page": journey["related_page"],
            "related_pages": journey["related_pages"],
            "back_url": back_url,
            "detail_query": detail_query,
            "retry_guidance": retry_guidance,
            "now": utcnow(),
            "preview_run_due": preview_run_due,
            "subject": subject,
            "current_order": current_order,
            "case_order_invalid": case_order_invalid,
            "freshness_differences": freshness_differences,
            "freshness_comparison": approval_freshness_comparison(db, entity)
            if kind == "approval"
            else [],
            "approval_history": approval_history,
            "approval_history_total": approval_history_total,
            "approval_history_page": approval_history_page,
            "approval_history_pages": approval_history_pages,
            "latest_approval": latest_approval,
            "approval_revision_rows": approval_revision_rows,
            "prior_approval": prior_approval,
            "prior_blocking_approval": prior_blocking_approval,
            "prior_outcome_pending": bool(prior_blocking_execution or prior_blocking_approval),
            "missing_own_execution": missing_own_execution,
            "conflicting_own_execution": conflicting_own_execution,
            "prior_blocking_state": (
                "reconciled_completed"
                if prior_blocking_approval
                and prior_blocking_approval.execution_status == "reconciled_completed"
                and valid_confirmation(db, prior_blocking_approval)
                else prior_blocking_execution.state
                if prior_blocking_execution
                else "missing_execution"
                if prior_blocking_approval
                else None
            ),
            "refresh_blocked_by_execution": refresh_blocked_by_execution,
            "reconciliation": reconciliation,
            "reconciliation_valid": reconciliation_valid,
            "previous_reconciliation": previous_reconciliation,
            "reconciliation_history": reconciliation_history,
            "reconciliation_history_total": reconciliation_history_total,
            "reconciliation_history_page": reconciliation_history_page,
            "reconciliation_history_pages": reconciliation_history_pages,
            "reconciliation_page_url": reconciliation_page_url,
            "ambiguous_execution": ambiguous_execution,
            "own_action_execution": own_action_execution,
            "record_guidance": guidance,
            "scope_blocked": scope_blocked,
            "decision_error": decision_error,
            "reconciliation_form": reconciliation_form or {"errors": {}, "values": {}},
            "scenario_id": scenario_id,
            "refresh_supported": refresh_supported,
            "order_link_candidate": order_link_candidate,
            "preview_can_demonstrate_blocked": not scope_blocked
            and settings.preview_mode
            and kind == "approval"
            and entity.status == "pending"
            and (entity.kind, entity.subject_type, entity.proposed_action) not in ACTION_CONTRACTS
            and not entity.replacement_approval_id
            and not refresh_blocked_by_execution,
        },
        status_code=status_code,
    )


@router.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(
    order_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("order", order_id, request, actor, db)


@router.get("/cases/{case_id}", response_class=HTMLResponse)
def case_detail(
    case_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("case", case_id, request, actor, db)


@router.get("/approvals/{approval_id}", response_class=HTMLResponse)
def approval_detail(
    approval_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("approval", approval_id, request, actor, db)


@router.get("/deliveries/{delivery_id}", response_class=HTMLResponse)
def delivery_detail(
    delivery_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("delivery", delivery_id, request, actor, db)


@router.post("/deliveries/{delivery_id}/retry")
def retry_delivery(
    delivery_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    bound_transaction_lock_wait(db)
    delivery = db.scalar(
        select(Delivery)
        .where(Delivery.id == delivery_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not delivery:
        raise HTTPException(404) from None
    if settings.shopify_store_domain and delivery.shop_domain != settings.shopify_store_domain:
        raise HTTPException(409, "Delivery does not belong to the selected store")
    if delivery.status not in ("failed", "exhausted"):
        raise HTTPException(409, "Delivery is not retryable or already queued")
    verify_mutation_actor(request, db, actor)
    delivery.status = "received"
    # Manual requeue must not shorten an existing backoff deadline.
    audit(
        db,
        "delivery",
        delivery.id,
        "manual_retry_queued",
        actor,
        correlation_id=delivery.webhook_id,
    )
    db.commit()
    suffix, _ = record_navigation(request.query_params, "delivery")
    return RedirectResponse(f"/deliveries/{delivery_id}{suffix}", status_code=303)


@router.post("/approvals/{approval_id}/decision")
def approval_decision(
    approval_id: int,
    request: Request,
    background: BackgroundTasks,
    decision: str = Form(...),
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if decision not in ("approved", "rejected"):
        raise HTTPException(422, "invalid decision")
    try:
        approval = decide_approval(
            db,
            approval_id,
            decision,
            actor,
            on_approved=execute_preview_approval if settings.preview_mode else None,
            authorize_change=lambda: verify_mutation_actor(request, db, actor),
        )
    except LookupError:
        raise HTTPException(404) from None
    except ApprovalEvidenceStale:
        return detail_response(
            "approval",
            approval_id,
            request,
            actor,
            db,
            status_code=409,
            decision_error="The evidence changed. Review the current facts before deciding.",
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if decision != approval.status and "text/html" in request.headers.get("accept", ""):
        db.rollback()
        return detail_response(
            "approval",
            approval_id,
            request,
            actor,
            db,
            status_code=409,
            decision_error=(
                "Your decision was not saved because this approval changed. "
                "Review the recorded decision and current recovery options."
            ),
        )
    if decision == "approved" and approval.status == "approved":
        notify(background, "approvals")
    scenario_id = request.query_params.get("from_scenario")
    if (
        settings.preview_mode
        and scenario_id
        and preview_scenario_contains(db, scenario_id, "approval", approval_id)
    ):
        scenario = load_preview_scenario(db, scenario_id)
        return RedirectResponse(f"/demo/scenarios/{scenario['scenario_id']}", status_code=303)
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{approval_id}{suffix}", status_code=303)


@router.post("/approvals/{approval_id}/refresh")
def refresh_approval_route(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    observed_order_link: str | None = Form(None, min_length=64, max_length=64),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    try:
        replacement = refresh_approval(
            db,
            approval_id,
            actor,
            observed_order_link=observed_order_link,
            authorize_change=lambda: verify_mutation_actor(request, db, actor),
        )
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    candidate = request.query_params.get("from_scenario")
    if (
        settings.preview_mode
        and candidate
        and preview_scenario_contains(db, candidate, "approval", replacement.id)
    ):
        scenario = load_preview_scenario(db, candidate)
        return RedirectResponse(f"/demo/scenarios/{scenario['scenario_id']}", status_code=303)
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{replacement.id}{suffix}", status_code=303)


@router.post("/approvals/{approval_id}/reconcile")
def reconcile_approval_route(
    approval_id: int,
    request: Request,
    outcome: str = Form(...),
    explanation: str = Form(...),
    reference: str = Form(""),
    scenario_id: int | None = Form(None),
    observed_revision: int = Form(0, ge=0),
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    valid_text = valid_text_fields(outcome, explanation, reference)
    errors = reconciliation_field_errors(outcome, explanation, reference)
    if errors or not valid_text:
        status = 422 if not valid_text else 409
        if "text/html" in request.headers.get("accept", ""):
            values = {
                name: value
                for name, value, limit in (
                    ("outcome", outcome, 40),
                    ("explanation", explanation, 2000),
                    ("reference", reference, 240),
                )
                if valid_text_fields(value) and len(value) <= limit
            }
            return detail_response(
                "approval",
                approval_id,
                request,
                actor,
                db,
                status_code=status,
                reconciliation_form={
                    "errors": errors,
                    "values": values,
                    "observed_revision": observed_revision,
                },
            )
        if not valid_text:
            raise HTTPException(422, "Invalid reconciliation fields")
        raise HTTPException(409, next(iter(errors.values())))
    try:
        reconcile_approval_execution(
            db,
            approval_id,
            outcome,
            explanation,
            reference,
            actor,
            synthetic=settings.preview_mode,
            observed_revision=observed_revision,
            authorize_change=lambda: verify_mutation_actor(request, db, actor),
        )
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        db.rollback()
        if "text/html" in request.headers.get("accept", ""):
            suffix, _ = record_navigation(request.query_params, "approval")
            return templates.TemplateResponse(
                request,
                "error.html",
                {
                    "request": request,
                    "actor": actor,
                    "csrf": csrf(request),
                    "title": "Review the reconciliation",
                    "message": str(exc),
                    "return_href": f"/approvals/{approval_id}{suffix}#approval-actions",
                    "return_label": "Review current approval",
                },
                status_code=409,
            )
        raise HTTPException(409, str(exc)) from None
    candidate = request.query_params.get("from_scenario") or scenario_id
    if (
        settings.preview_mode
        and candidate
        and preview_scenario_contains(db, candidate, "approval", approval_id)
    ):
        scenario = load_preview_scenario(db, candidate)
        return RedirectResponse(f"/demo/scenarios/{scenario['scenario_id']}", status_code=303)
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{approval_id}{suffix}", status_code=303)


@router.post("/approvals/{approval_id}/retry")
def retry(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    try:
        queue_approval_retry(
            db,
            approval_id,
            actor,
            authorize_change=lambda: verify_mutation_actor(request, db, actor),
        )
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{approval_id}{suffix}", status_code=303)


@router.post("/approvals/{approval_id}/preview-run")
def preview_run(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not settings.preview_mode:
        raise HTTPException(404) from None
    approval = db.get(Approval, approval_id)
    if not approval:
        raise HTTPException(404) from None
    if approval.replacement_approval_id:
        raise HTTPException(409, "This approval was replaced and cannot run")
    if approval.status != "approved" or approval.execution_status not in ("queued", "retryable"):
        raise HTTPException(409, "This preview action is not ready for a local mock attempt")
    if approval.next_attempt_at and as_utc(approval.next_attempt_at) > utcnow():
        raise HTTPException(409, "The recorded backoff deadline has not arrived")
    execute_preview_approval(db, approval, actor)
    audit(db, "approval", approval.id, "preview_mock_attempt_requested", actor)
    db.commit()
    scenario_id = request.query_params.get("from_scenario")
    if scenario_id and preview_scenario_contains(db, scenario_id, "approval", approval_id):
        scenario = load_preview_scenario(db, scenario_id)
        return RedirectResponse(f"/demo/scenarios/{scenario['scenario_id']}", status_code=303)
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{approval_id}{suffix}", status_code=303)


@router.post("/cases/{case_id}/retry")
def retry_case(
    case_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(support_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    bound_transaction_lock_wait(db)
    case = db.scalar(
        select(Case)
        .where(Case.id == case_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not case:
        raise HTTPException(404) from None
    if not case_scope_allowed(db, case.id):
        raise HTTPException(409, "Inquiry is outside the selected store or lacks scope evidence")
    if case.status not in ("failed", "exhausted"):
        raise HTTPException(409, "Case is not retryable")
    verify_mutation_actor(request, db, actor)
    case.status = "queued"
    # Preserve the earliest safe retry time, including manual requests.
    audit(
        db,
        "case",
        case.id,
        "manual_retry_queued",
        actor,
        correlation_id=case.correlation_id,
    )
    db.commit()
    suffix, _ = record_navigation(request.query_params, "case")
    return RedirectResponse(f"/cases/{case.id}{suffix}", 303)


def support_form_response(
    request,
    actor,
    request_key,
    *,
    values=None,
    errors=None,
    status=200,
    conflict_case_id=None,
    separate_prepared=False,
):
    return templates.TemplateResponse(
        request,
        "support.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "mock": True,
            "llm": settings.llm_mode,
            "request_key": request_key,
            "values": values or {},
            "errors": errors or {},
            "title": "New inquiry",
            "conflict_case_id": conflict_case_id,
            "separate_prepared": separate_prepared,
        },
        status_code=status,
    )


@router.get("/support", response_class=HTMLResponse)
def support_form(request: Request, actor=Depends(support_operator)):
    return support_form_response(request, actor, uuid.uuid4().hex)


@router.post("/support")
def support_submit(
    request: Request,
    message: str = Form(...),
    order_ref: str = Form(""),
    email: str = Form(""),
    request_key: str = Form(...),
    csrf_token: str = Form(...),
    intent: str = Form("queue"),
    actor=Depends(support_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if intent not in ("queue", "prepare_separate"):
        raise HTTPException(422, "Unsupported inquiry action")
    errors = {}
    values = {}
    for name, value, maximum in (
        ("message", message, 5000),
        ("order_ref", order_ref, 100),
        ("email", email, 320),
    ):
        if len(value) > maximum or not valid_text_fields(value):
            errors[name] = f"Enter valid text of at most {maximum} characters."
        else:
            values[name] = value
    if not message.strip():
        errors["message"] = "Enter a customer message."
    if not request_key.strip() or len(request_key) > 150 or not valid_text_fields(request_key):
        errors["request_key"] = "This form has an invalid request key. Open a new inquiry."
    if errors:
        if "text/html" in request.headers.get("accept", ""):
            return support_form_response(
                request,
                actor,
                request_key if "request_key" not in errors else "",
                values=values,
                errors=errors,
                status=422,
            )
        raise HTTPException(422, "Check the inquiry fields")
    try:
        if intent == "prepare_separate":
            new_key = prepare_separate_support_key(
                db, message, order_ref or None, email or None, request_key
            )
            return support_form_response(
                request,
                actor,
                new_key,
                values=values,
                separate_prepared=True,
            )
        case = queue_support(
            db,
            message,
            order_ref or None,
            email or None,
            request_key=request_key,
            actor=actor,
            authorize_change=lambda: verify_mutation_actor(request, db, actor),
        )
    except SupportRequestKeyConflict:
        db.rollback()
        detail = (
            "There is no conflicting saved inquiry to separate."
            if intent == "prepare_separate"
            else "This request key is already associated with different inquiry details."
        )
        if "text/html" in request.headers.get("accept", ""):
            existing_id = db.scalar(
                select(Case.id).where(Case.request_key == request_key, case_scope_condition())
            )
            return support_form_response(
                request,
                actor,
                request_key,
                values=values,
                errors={"request_key": detail},
                status=409,
                conflict_case_id=existing_id if intent == "queue" else None,
            )
        raise HTTPException(409, detail) from None
    return RedirectResponse(f"/cases/{case.id}", status_code=303)
