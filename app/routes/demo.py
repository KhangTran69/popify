"""Guided demo and isolated preview scenario routes."""

import json
import logging
import uuid
from datetime import timedelta
from math import ceil

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import Approval, Case, Delivery, Order, utcnow
from app.preview_scenarios import (
    SCENARIO_GUIDANCE,
    SCENARIOS,
    latest_reconciliations,
    load_preview_scenario,
    related_approval_ids,
    start_preview_scenario,
    unresolved_related_approvals,
)
from app.routes.deps import admin_operator, csrf, operator, verify_csrf
from app.scenario_view import build_scenario_view
from app.services import (
    SupportRequestKeyConflict,
    as_utc,
    audit,
    parse_dt,
    queue_support,
)
from app.templating import templates

log = logging.getLogger("commerceops")
router = APIRouter()


@router.get("/demo", response_class=HTMLResponse)
def guided_demo_home(
    request: Request,
    page: int = Query(1, ge=1),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    preview_scenarios_query = (
        select(Approval)
        .join(Case, (Approval.subject_type == "case") & (Approval.subject_id == Case.id))
        .where(Approval.replacement_approval_id.is_(None), Case.correlation_id.like("preview:%"))
    )
    preview_total = (
        (db.scalar(select(func.count()).select_from(preview_scenarios_query.subquery())) or 0)
        if settings.preview_mode
        else 0
    )
    preview_pages = max(1, ceil(preview_total / 12))
    page = min(page, preview_pages)
    preview_examples = (
        db.scalars(
            preview_scenarios_query.order_by(Approval.id.desc()).offset((page - 1) * 12).limit(12)
        ).all()
        if settings.preview_mode
        else []
    )
    preview_reconciliations = latest_reconciliations(db, [item.id for item in preview_examples])
    preview_related_uncertain = unresolved_related_approvals(
        db, [item.id for item in preview_examples]
    )
    preview_related_completed = related_approval_ids(
        db, [item.id for item in preview_examples], ("succeeded", "reconciled_completed")
    )
    return templates.TemplateResponse(
        request,
        "demo_preview.html" if settings.preview_mode else "demo.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Guided demo",
            "delivery": None,
            "delay_hours": settings.order_delay_hours,
            "preview_examples": preview_examples,
            "preview_reconciliations": preview_reconciliations,
            "preview_related_uncertain": preview_related_uncertain,
            "preview_related_completed": preview_related_completed,
            "preview_scenarios": SCENARIOS,
            "preview_scenario_descriptions": SCENARIO_GUIDANCE,
            "preview_total": preview_total,
            "preview_page": page,
            "preview_pages": preview_pages,
        },
    )


@router.post("/demo/preview/scenarios")
def preview_scenario_create(
    request: Request,
    scenario: str = Form(...),
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not settings.preview_mode:
        raise HTTPException(404)
    try:
        approval = start_preview_scenario(db, scenario, actor)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return RedirectResponse(f"/demo/scenarios/{approval.id}", status_code=303)


@router.get("/demo/scenarios/{approval_id}", response_class=HTMLResponse)
def preview_scenario_detail(
    approval_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    if not settings.preview_mode:
        raise HTTPException(404)
    try:
        reconciliation_page = max(1, int(request.query_params.get("reconciliation_page", "1")))
        revision_page = max(1, int(request.query_params.get("revision_page", "1")))
        audit_page = max(1, int(request.query_params.get("audit_page", "1")))
    except ValueError:
        reconciliation_page, revision_page, audit_page = 1, 1, 1
    scenario = load_preview_scenario(
        db, approval_id, reconciliation_page, revision_page, audit_page
    )
    if not scenario:
        raise HTTPException(404, "Synthetic scenario not found")
    view = build_scenario_view(db, scenario)
    return templates.TemplateResponse(
        request,
        "demo_scenario.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": f"Scenario · {scenario['name'].title()}",
            "scenario": scenario,
            **view,
        },
    )


@router.post("/demo/start")
def guided_demo_start(
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    run_id = uuid.uuid4().hex[:12]
    now = utcnow()
    payload = {
        "id": f"guided-{run_id}",
        "name": f"#GUIDE-{run_id[:6].upper()}",
        "email": "alex@example.test",
        "currency": "USD",
        "total_price": "84.00",
        "financial_status": "paid",
        "fulfillment_status": None,
        "created_at": (now - timedelta(hours=settings.order_delay_hours + 1)).isoformat(),
        "updated_at": now.isoformat(),
    }
    delivery = Delivery(
        webhook_id=f"guided-{run_id}",
        topic="orders/create",
        shop_domain="demo.myshopify.com",
        payload=payload,
        status="received",
    )
    db.add(delivery)
    db.flush()
    audit(
        db,
        "delivery",
        delivery.id,
        "guided_demo_started",
        actor,
        details={"mode": "mock", "workflow": "01"},
        correlation_id=delivery.webhook_id,
    )
    db.commit()
    return RedirectResponse(f"/demo/{delivery.id}", status_code=303)


def guided_demo_records(delivery, db):
    order = db.scalar(
        select(Order).where(
            Order.shop_domain == delivery.shop_domain,
            Order.external_id == str(delivery.payload.get("id")),
        )
    )
    exception = None
    case = None
    reply = None
    if order:
        exception = db.scalar(
            select(Approval).where(
                Approval.kind == "exception",
                Approval.subject_type == "order",
                Approval.subject_id == order.id,
                Approval.proposed_action == "review_delayed_order",
            )
        )
        case = db.scalar(select(Case).where(Case.request_key == f"guided-support:{delivery.id}"))
        if case:
            reply = db.scalar(
                select(Approval).where(
                    Approval.kind == "support",
                    Approval.subject_type == "case",
                    Approval.subject_id == case.id,
                    Approval.proposed_action == "send_reply",
                )
            )
    automatic_work_pending = (
        delivery.status in ("received", "failed")
        or (order is not None and exception is None)
        or (case is not None and case.status in ("queued", "failed"))
        or any(
            approval is not None
            and approval.status == "approved"
            and approval.execution_status in ("queued", "retryable")
            for approval in (exception, reply)
        )
    )
    return order, exception, case, reply, automatic_work_pending


@router.get("/demo/{delivery_id}", response_class=HTMLResponse)
def guided_demo(
    delivery_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    delivery = db.get(Delivery, delivery_id)
    if not delivery or not delivery.webhook_id.startswith("guided-"):
        raise HTTPException(404, "Guided demo run not found")
    order, exception, case, reply, automatic_work_pending = guided_demo_records(delivery, db)
    source_created = order.created_at if order else parse_dt(delivery.payload.get("created_at"))
    order_age_hours = max(0, int((utcnow() - as_utc(source_created)).total_seconds() // 3600))
    return templates.TemplateResponse(
        request,
        "demo.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Guided demo",
            "delivery": delivery,
            "order": order,
            "exception": exception,
            "case": case,
            "reply": reply,
            "auto_refresh": automatic_work_pending,
            "delay_hours": settings.order_delay_hours,
            "order_age_hours": order_age_hours,
            "now": utcnow(),
        },
    )


@router.post("/demo/{delivery_id}/support")
def guided_demo_support(
    delivery_id: int,
    request: Request,
    message: str = Form(...),
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    delivery = db.get(Delivery, delivery_id)
    if not delivery or not delivery.webhook_id.startswith("guided-"):
        raise HTTPException(404, "Guided demo run not found")
    order, exception, _, _, _ = guided_demo_records(delivery, db)
    if not order or not exception:
        raise HTTPException(409, "Run the order and exception workflows before drafting support.")
    message = message.strip()
    if not message or len(message) > 1000:
        raise HTTPException(422, "Enter a message between 1 and 1000 characters.")
    try:
        queue_support(
            db,
            message,
            order.order_number,
            order.email,
            request_key=f"guided-support:{delivery.id}",
            actor=actor,
        )
    except SupportRequestKeyConflict:
        raise HTTPException(
            409, "This guided run already has a different support inquiry."
        ) from None
    return RedirectResponse(f"/demo/{delivery.id}", status_code=303)


@router.post("/demo/{delivery_id}/run/{phase}")
def guided_demo_run_workflow(
    delivery_id: int,
    phase: str,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if settings.preview_mode:
        raise HTTPException(409, "n8n workflow execution is disabled in the isolated preview.")
    triggers = {
        "order": (1, "orders/process"),
        "support": (2, "support/triage"),
        "exceptions": (3, "exceptions/scan"),
    }
    if phase not in triggers:
        raise HTTPException(404, "Workflow step not found")
    delivery = db.get(Delivery, delivery_id)
    if not delivery or not delivery.webhook_id.startswith("guided-"):
        raise HTTPException(404, "Guided demo run not found")
    _, _, case, _, _ = guided_demo_records(delivery, db)
    if phase == "support" and case is None:
        raise HTTPException(409, "Queue a support inquiry before running triage.")
    number, path = triggers[phase]
    audit(
        db,
        "workflow",
        number,
        "guided_demo_triggered",
        actor,
        details={"source": "guided_demo"},
        correlation_id=delivery.webhook_id,
    )
    db.commit()
    try:
        response = httpx.post(
            f"{settings.n8n_base_url.rstrip('/')}/webhook/commerceops/{path}",
            timeout=15,
        )
        response.raise_for_status()
    except (httpx.RequestError, httpx.HTTPStatusError):
        log.warning(
            json.dumps(
                {
                    "event": "guided_workflow_trigger_failed",
                    "workflow": number,
                    "correlation_id": delivery.webhook_id,
                }
            )
        )
        raise HTTPException(
            503, "n8n did not respond. Check its health, then retry this step."
        ) from None
    return RedirectResponse(f"/demo/{delivery.id}", status_code=303)


@router.post("/api/demo/order")
def demo_order(
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)

    payload = {
        "id": f"DEMO-{uuid.uuid4().hex[:6]}",
        "name": f"#D{uuid.uuid4().hex[:5].upper()}",
        "email": "alex@example.test",
        "currency": "USD",
        "total_price": "84.00",
        "fulfillment_status": None,
        "financial_status": "paid",
        "created_at": utcnow().isoformat(),
        "updated_at": utcnow().isoformat(),
    }
    d = Delivery(
        webhook_id="demo-" + uuid.uuid4().hex,
        topic="orders/create",
        shop_domain="demo.myshopify.com",
        payload=payload,
        status="received",
    )
    db.add(d)
    db.flush()
    audit(db, "delivery", d.id, "synthetic_delivery_received", actor, correlation_id=d.webhook_id)
    db.commit()
    db.refresh(d)
    return RedirectResponse(f"/deliveries/{d.id}", 303)
