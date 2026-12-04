import json
import logging
import os
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from math import ceil
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, literal, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from app.config import canonical_shop_domain, settings
from app.db import engine, get_db
from app.identity import (
    ROLES,
    manage_account,
    managed_login,
    revoke_session,
    session_account,
)
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    ExecutionReconciliation,
    LoginBucket,
    OperatorAccount,
    OperatorSession,
    Order,
    utcnow,
)
from app.observability import PROM_CONTENT_TYPE, render_metrics
from app.operations import operational_snapshot, workflow_activity
from app.presentation import record_navigation, retry_guidance, snapshot_utc
from app.preview_scenarios import (
    SCENARIO_GUIDANCE,
    SCENARIOS,
    execute_preview_approval,
    latest_reconciliations,
    load_preview_scenario,
    preview_scenario_contains,
    related_approval_ids,
    start_preview_scenario,
    unresolved_related_approvals,
)
from app.privacy import minimized_order_payload, valid_text_fields
from app.record_journey import load_record_journey, record_guidance
from app.recovery import RECOVERY_CATEGORIES, recovery_counts, recovery_page
from app.scenario_view import build_scenario_view
from app.schema import ledger_is_current
from app.security import (
    RequestBodyLimitMiddleware,
    secure_equal,
    valid_integration_secret,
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
    execute_approved,
    execution_reconciliation_history,
    parse_dt,
    prior_terminal_execution,
    process_delivery,
    queue_approval_retry,
    queue_support,
    reconcile_approval_execution,
    refresh_approval,
    verify_shopify,
)
from app.workers import (
    heartbeat,
    process_next_delivery,
    process_next_support,
    run_batch,
    scan_delayed_orders,
)

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("commerceops")
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["utc"] = lambda value: (
    as_utc(value).strftime("%d %b %Y · %H:%M UTC") if value else "Not recorded"
)
templates.env.filters["snapshot_utc"] = snapshot_utc
templates.env.globals["preview_mode"] = settings.preview_mode
templates.env.globals["demo_enabled"] = settings.preview_mode or not (
    settings.managed_identity and os.environ.get("POPIFY_ENV", "production").lower() == "production"
)

_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 5
_LOGIN_BUCKET_LIMIT = 10_000
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()


def _login_rate_keys(request: Request, username: str) -> tuple[str, str]:
    client_ip = request.client.host if request.client is not None else "unknown"
    return (f"ip:{client_ip}", f"account:{username.strip().casefold()}")


def _check_login_attempt(
    request: Request, username: str, password: str, now: float
) -> tuple[bool, int]:
    keys = _login_rate_keys(request, username)
    with _LOGIN_ATTEMPTS_LOCK:
        for key in list(_LOGIN_ATTEMPTS):
            recent = [
                attempted_at
                for attempted_at in _LOGIN_ATTEMPTS[key]
                if now - attempted_at < _LOGIN_WINDOW_SECONDS
            ]
            if recent:
                _LOGIN_ATTEMPTS[key] = recent
            else:
                del _LOGIN_ATTEMPTS[key]
        valid = secure_equal(username, settings.operator_username) and secure_equal(
            password, settings.operator_password
        )
        if valid:
            for key in keys:
                _LOGIN_ATTEMPTS.pop(key, None)
            return True, 0
        waits = [
            max(1, int(_LOGIN_WINDOW_SECONDS - (now - attempts[0])))
            for key in keys
            if len(attempts := _LOGIN_ATTEMPTS.get(key, [])) >= _LOGIN_MAX_FAILURES
        ]
        if waits:
            return False, max(waits)
        for key in keys:
            _LOGIN_ATTEMPTS.setdefault(key, []).append(now)
        while len(_LOGIN_ATTEMPTS) > _LOGIN_BUCKET_LIMIT:
            oldest = min(
                _LOGIN_ATTEMPTS,
                key=lambda key: _LOGIN_ATTEMPTS[key][-1],
            )
            del _LOGIN_ATTEMPTS[oldest]
        return False, 0


@asynccontextmanager
async def lifespan(app):
    environment = os.environ.get("POPIFY_ENV", "production").lower()
    if not settings.preview_mode and environment not in {"development", "production"}:
        raise RuntimeError("POPIFY_ENV must be development or production.")
    if not settings.preview_mode and environment == "production":
        if not settings.managed_identity or engine.dialect.name != "postgresql":
            raise RuntimeError("Production requires managed operator identity and PostgreSQL.")
        if settings.shopify_webhook_secret and not settings.shopify_store_domain:
            raise RuntimeError("Production Shopify intake requires a store allowlist.")
        if settings.llm_mode == "openai" and not settings.allow_external_ai:
            raise RuntimeError("External AI processing requires explicit configuration approval.")
        required = {
            "APP_SECRET": settings.app_secret,
            "N8N_WEBHOOK_SECRET": settings.n8n_webhook_secret,
            "N8N_ENCRYPTION_KEY": os.environ.get("N8N_ENCRYPTION_KEY", ""),
        }
        placeholders = {
            "local-development-secret-change-me",
            "change-me-in-real-use",
            "replace-with-a-random-url-safe-password",
            "demo-change-me",
            "local-demo-secret",
            "replace-with-random-key-before-sharing",
        }
        missing = [name for name, value in required.items() if not value or value in placeholders]
        if missing:
            raise RuntimeError(
                "Production requires non-placeholder values for: " + ", ".join(missing)
            )
        minimum_lengths = {
            "APP_SECRET": (settings.app_secret, 32),
            "N8N_WEBHOOK_SECRET": (settings.n8n_webhook_secret, 32),
            "N8N_ENCRYPTION_KEY": (os.environ.get("N8N_ENCRYPTION_KEY", ""), 32),
        }
        weak = [name for name, (value, minimum) in minimum_lengths.items() if len(value) < minimum]
        if weak:
            raise RuntimeError("Production values are too short for: " + ", ".join(weak))
        if len(set(required.values())) != len(required):
            raise RuntimeError(
                "Production application, worker and n8n encryption secrets must be distinct."
            )
        if os.environ.get("COOKIE_SECURE", "false").lower() != "true":
            raise RuntimeError("COOKIE_SECURE=true is required in production.")
    with engine.connect() as connection:
        connection.execute(select(1))
    yield


app = FastAPI(
    title="CommerceOps",
    lifespan=lifespan,
    docs_url=None if settings.managed_identity else "/docs",
    redoc_url=None if settings.managed_identity else "/redoc",
    openapi_url=None if settings.managed_identity else "/openapi.json",
)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.app_secret,
    same_site="lax",
    max_age=settings.operator_session_minutes * 60 if settings.managed_identity else 8 * 60 * 60,
    https_only=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
)


app.add_middleware(RequestBodyLimitMiddleware)


@app.middleware("http")
async def block_live_integrations_in_preview(request: Request, call_next):
    if settings.preview_mode and (
        request.url.path.startswith("/api/n8n/") or request.url.path.startswith("/webhooks/")
    ):
        return JSONResponse(
            {"detail": "Live integrations are disabled in the isolated preview."},
            status_code=409,
        )
    if (
        settings.managed_identity
        and not settings.preview_mode
        and os.environ.get("POPIFY_ENV", "production").lower() == "production"
        and (request.url.path == "/demo" or request.url.path.startswith(("/demo/", "/api/demo/")))
    ):
        return JSONResponse(
            {"detail": "Synthetic demo routes are disabled in production."}, status_code=404
        )
    return await call_next(request)


def operator(request: Request, db: Session = Depends(get_db)):
    if settings.managed_identity and not settings.preview_mode:
        # Ordinary managed mutations hold account/session read locks through the
        # business transaction. Account administration uses its own serialized
        # revalidation instead, avoiding inverted account lock order.
        lock_mutation = request.method in {"POST", "PUT", "PATCH", "DELETE"} and not (
            request.url.path.startswith("/operators/") or request.url.path == "/logout"
        )
        account = session_account(
            db, request.session.get("identity_token"), lock_mutation=lock_mutation
        )
        if account:
            request.state.operator_account = account
            request.state.operator_role = account.role
            request.state.operator_name = account.username
            return account.username
    else:
        actor = request.session.get("operator")
        if isinstance(actor, str) and actor and secure_equal(actor, settings.operator_username):
            request.state.operator_role = "admin"
            request.state.operator_name = actor
            return actor
    request.session.clear()
    raise HTTPException(401, "Sign in to access the operator console")


def require_roles(*roles):
    def authorized(request: Request, actor=Depends(operator)):
        if request.state.operator_role not in roles:
            raise HTTPException(403, "Your operator role cannot perform this action.")
        return actor

    return authorized


support_operator = require_roles("admin", "support")
review_operator = require_roles("admin", "reviewer")
admin_operator = require_roles("admin")


def csrf(request):
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request, token):
    if settings.managed_identity:
        fetch_sites = request.headers.getlist("sec-fetch-site")
        if len(fetch_sites) > 1 or (
            fetch_sites and fetch_sites[0].lower() not in {"same-origin", "none"}
        ):
            raise HTTPException(403, "Cross-origin form submission denied")
        origins = request.headers.getlist("origin")
        if len(origins) > 1 or (
            origins
            and (
                origins[0] == "null"
                or (settings.operator_origin and origins != [settings.operator_origin])
            )
        ):
            raise HTTPException(403, "Cross-origin form submission denied")
    expected = request.session.get("csrf", "")
    if not expected or not secure_equal(expected, token):
        raise HTTPException(403, "invalid CSRF token")


@app.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(select(1))
    except Exception:  # noqa: BLE001 - health boundary returns sanitized failure
        raise HTTPException(503, "database unavailable") from None
    return {
        "status": "ok",
        "mode": "isolated_preview" if settings.preview_mode else "mock_actions",
        "llm": (
            "openai" if (settings.llm_mode == "openai" and settings.openai_api_key) else "mock"
        ),
    }


@app.get("/metrics")
def metrics(db: Session = Depends(get_db)):
    return PlainTextResponse(render_metrics(db), media_type=PROM_CONTENT_TYPE)


@app.get("/live")
def liveness():
    return {"status": "ok"}


@app.get("/ready")
def readiness(db: Session = Depends(get_db)):
    try:
        for model in (
            Order,
            Delivery,
            Case,
            Approval,
            ActionExecution,
            Audit,
            ExecutionReconciliation,
        ):
            # Validate mapped columns as well as table existence without reading customer records.
            db.execute(select(model).limit(0))
        if settings.managed_identity and not settings.preview_mode:
            if db.get_bind().dialect.name == "postgresql" and not ledger_is_current(db):
                return JSONResponse({"status": "not_ready"}, status_code=503)
            for model in (OperatorAccount, OperatorSession, LoginBucket):
                db.execute(select(model).limit(0))
            if not db.scalar(
                select(OperatorAccount.id)
                .where(OperatorAccount.active.is_(True), OperatorAccount.role == "admin")
                .limit(1)
            ):
                return JSONResponse({"status": "not_ready"}, status_code=503)
    except Exception:  # noqa: BLE001 - readiness fails closed without exposing internals
        return JSONResponse({"status": "not_ready"}, status_code=503)
    return {"status": "ready"}


@app.get("/api/ops/status")
def operational_status(actor=Depends(operator), db: Session = Depends(get_db)):
    return operational_snapshot(db, preview=settings.preview_mode)


@app.get("/operations", response_class=HTMLResponse)
def operations_page(request: Request, actor=Depends(operator), db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        request,
        "operations.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Operational status",
            "snapshot": operational_snapshot(db, preview=settings.preview_mode),
        },
    )


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(
        request, "login.html", {"request": request, "csrf": csrf(request)}
    )


@app.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    now = time.monotonic()
    identity_token = None
    if settings.preview_mode:
        valid = secure_equal(username, settings.operator_username) and secure_equal(
            password, settings.operator_password
        )
        retry_after = 0
    elif settings.managed_identity:
        account, identity_token, retry_after = managed_login(
            db,
            username,
            password,
            request.client.host if request.client else "unknown",
            previous_token=request.session.get("identity_token"),
        )
        valid = account is not None
    else:
        valid, retry_after = _check_login_attempt(request, username, password, now)
    if retry_after:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "csrf": csrf(request),
                "error": "Too many sign-in attempts. Try again later.",
            },
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    if not valid:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "csrf": csrf(request),
                "error": "The username or password is incorrect.",
            },
            status_code=401,
        )
    request.session.clear()
    if identity_token:
        request.session["identity_token"] = identity_token
    else:
        request.session["operator"] = username
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if settings.managed_identity and not settings.preview_mode:
        revoke_session(db, request.session.get("identity_token"), request.state.operator_account)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/operators", response_class=HTMLResponse)
def operators_page(
    request: Request,
    page: int = Query(1, ge=1, le=1000),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    if not settings.managed_identity or settings.preview_mode:
        raise HTTPException(404)
    size = 30
    rows = db.execute(
        select(
            OperatorAccount.id,
            OperatorAccount.username,
            OperatorAccount.role,
            OperatorAccount.active,
            func.count(OperatorSession.token_hash).label("active_sessions"),
        )
        .outerjoin(
            OperatorSession,
            (OperatorSession.account_id == OperatorAccount.id)
            & (OperatorSession.expires_at > utcnow()),
        )
        .group_by(
            OperatorAccount.id,
            OperatorAccount.username,
            OperatorAccount.role,
            OperatorAccount.active,
        )
        .order_by(OperatorAccount.username)
        .offset((page - 1) * size)
        .limit(size + 1)
    ).all()
    return templates.TemplateResponse(
        request,
        "operators.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Operator accounts",
            "operators": rows[:size],
            "page": page,
            "has_next": len(rows) > size,
            "roles": ROLES,
        },
    )


@app.post("/operators/{username}")
def operator_update(
    username: str,
    request: Request,
    action: str = Form(...),
    role: str = Form(""),
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not settings.managed_identity or settings.preview_mode:
        raise HTTPException(404)
    if action not in ("role", "disable", "enable", "revoke"):
        raise HTTPException(422, "Unsupported operator action.")
    if username == actor:
        raise HTTPException(
            409,
            "Use sign out for your own session; another administrator must change your account.",
        )
    try:
        manage_account(
            db,
            username,
            action,
            role=role,
            actor=actor,
            protect_last_admin=True,
            administrator_token=request.session.get("identity_token"),
        )
    except PermissionError:
        db.rollback()
        request.session.clear()
        raise HTTPException(403, "Administrator authorization changed. Sign in again.") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    return RedirectResponse("/operators", status_code=303)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, actor=Depends(operator), db: Session = Depends(get_db)):
    def count(model, *conditions):
        return db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0

    now = utcnow()
    recovery = recovery_counts(db, now)
    counts = {
        "orders": count(Order),
        "duplicates": count(Audit, Audit.event == "duplicate_delivery_ignored"),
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


@app.get("/recovery", response_class=HTMLResponse)
def recovery_workspace(
    request: Request,
    category: str = Query("", max_length=30),
    q: str = Query("", max_length=150),
    page: int = Query(1, ge=1),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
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


@app.get("/demo", response_class=HTMLResponse)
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


@app.post("/demo/preview/scenarios")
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
        raise HTTPException(422, str(exc)) from exc
    return RedirectResponse(f"/demo/scenarios/{approval.id}", status_code=303)


@app.get("/demo/scenarios/{approval_id}", response_class=HTMLResponse)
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


@app.post("/demo/start")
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


@app.get("/demo/{delivery_id}", response_class=HTMLResponse)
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


@app.post("/demo/{delivery_id}/support")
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


@app.post("/demo/{delivery_id}/run/{phase}")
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


@app.get("/queues/{section}", response_class=HTMLResponse)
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
                "scheduled",
                "eligible",
                "stale",
                "uncertain",
            ],
        ),
        "deliveries": (
            Delivery,
            Delivery.status,
            [Delivery.webhook_id, Delivery.error],
            ["received", "processed", "failed", "exhausted", "recovery", "scheduled", "eligible"],
        ),
    }
    if section not in configs:
        raise HTTPException(404, "Queue not found")
    model, state, fields, options = configs[section]
    conditions = []
    if section == "failures":
        conditions.extend(
            [
                state.in_(
                    [
                        "failed",
                        "retryable",
                        "exhausted",
                        "ambiguous",
                        "evidence_changed",
                        "invalid_action",
                    ]
                ),
                Approval.replacement_approval_id.is_(None),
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
                    for field in fields
                ]
            )
        )
    now = utcnow()
    if section == "failures" and status:
        if status == "scheduled":
            conditions.extend([state.in_(["retryable", "queued"]), Approval.next_attempt_at > now])
        elif status == "eligible":
            conditions.extend(
                [
                    state.in_(["retryable", "queued"]),
                    or_(Approval.next_attempt_at.is_(None), Approval.next_attempt_at <= now),
                ]
            )
        elif status == "stale":
            conditions.append(state == "evidence_changed")
        elif status == "uncertain":
            conditions.append(state == "ambiguous")
        else:
            conditions.append(state == status)
    elif status == "recovery" and section in ("cases", "deliveries"):
        conditions.append(state.in_(["failed", "exhausted"]))
    elif status == "scheduled" and section in ("cases", "deliveries"):
        conditions.extend([state == "failed", model.next_attempt_at > now])
    elif status == "eligible" and section in ("cases", "deliveries"):
        conditions.extend(
            [
                state.in_(["failed", "queued", "received"]),
                or_(model.next_attempt_at.is_(None), model.next_attempt_at <= now),
            ]
        )
    elif status:
        conditions.append(state == status)
    total = db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    pages = max(1, ceil(total / 12))
    page = min(page, pages)
    query = select(model)
    if section == "cases":
        query = query.options(selectinload(Case.order))
    rows = db.scalars(
        query.where(*conditions).order_by(model.id.desc()).offset((page - 1) * 12).limit(12)
    ).all()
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


def detail_response(kind, record_id, request, actor, db, status_code=200):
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
    current_order = None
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
    if kind == "approval":
        subject = db.get(Order if entity.subject_type == "order" else Case, entity.subject_id)
        current_order = (
            subject if entity.subject_type == "order" else subject.order if subject else None
        )
        freshness_differences = approval_freshness_differences(db, entity)
        prior_execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{entity.id}"
            )
        )
        own_action_execution = prior_execution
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
        refresh_blocked_by_execution = bool(
            prior_execution
            and prior_execution.state in ("started", "succeeded", "ambiguous")
            and not (reconciliation and reconciliation.outcome == "confirmed_not_executed")
        )
        refresh_blocked_by_execution = refresh_blocked_by_execution or bool(
            prior_blocking_execution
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
        events_by_approval = {}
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
    refresh_supported = bool(
        kind == "approval"
        and (entity.kind, entity.subject_type, entity.proposed_action) in ACTION_CONTRACTS
        and not refresh_blocked_by_execution
    )
    preview_run_due = bool(
        kind == "approval"
        and entity.execution_status in ("queued", "retryable")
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
        refresh_supported=refresh_supported,
        refresh_blocked=refresh_blocked_by_execution,
        related_total=journey["related_total"],
        action_execution=own_action_execution,
        preview_mode=settings.preview_mode,
        retry_due=preview_run_due,
    )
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
            "prior_outcome_pending": bool(prior_blocking_execution),
            "prior_blocking_state": (
                "reconciled_completed"
                if prior_blocking_approval
                and prior_blocking_approval.execution_status == "reconciled_completed"
                else prior_blocking_execution.state
                if prior_blocking_execution
                else None
            ),
            "refresh_blocked_by_execution": refresh_blocked_by_execution,
            "reconciliation": reconciliation,
            "previous_reconciliation": previous_reconciliation,
            "reconciliation_history": reconciliation_history,
            "reconciliation_history_total": reconciliation_history_total,
            "reconciliation_history_page": reconciliation_history_page,
            "reconciliation_history_pages": reconciliation_history_pages,
            "reconciliation_page_url": reconciliation_page_url,
            "ambiguous_execution": ambiguous_execution,
            "own_action_execution": own_action_execution,
            "record_guidance": guidance,
            "scenario_id": scenario_id,
            "refresh_supported": refresh_supported,
            "preview_can_demonstrate_blocked": settings.preview_mode
            and kind == "approval"
            and entity.status == "pending"
            and (entity.kind, entity.subject_type, entity.proposed_action) not in ACTION_CONTRACTS
            and not entity.replacement_approval_id
            and not refresh_blocked_by_execution,
        },
        status_code=status_code,
    )


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(
    order_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("order", order_id, request, actor, db)


@app.get("/cases/{case_id}", response_class=HTMLResponse)
def case_detail(
    case_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("case", case_id, request, actor, db)


@app.get("/approvals/{approval_id}", response_class=HTMLResponse)
def approval_detail(
    approval_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("approval", approval_id, request, actor, db)


@app.get("/deliveries/{delivery_id}", response_class=HTMLResponse)
def delivery_detail(
    delivery_id: int,
    request: Request,
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    return detail_response("delivery", delivery_id, request, actor, db)


@app.post("/deliveries/{delivery_id}/retry")
def retry_delivery(
    delivery_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    delivery = db.scalar(select(Delivery).where(Delivery.id == delivery_id).with_for_update())
    if not delivery:
        raise HTTPException(404)
    if delivery.status not in ("failed", "exhausted"):
        raise HTTPException(409, "Delivery is not retryable or already queued")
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


@app.post("/approvals/{approval_id}/decision")
def approval_decision(
    approval_id: int,
    request: Request,
    decision: str = Form(...),
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if decision not in ("approved", "rejected"):
        raise HTTPException(422, "invalid decision")
    try:
        decide_approval(
            db,
            approval_id,
            decision,
            actor,
            on_approved=execute_preview_approval if settings.preview_mode else None,
        )
    except LookupError:
        raise HTTPException(404) from None
    except ApprovalEvidenceStale:
        return detail_response("approval", approval_id, request, actor, db, status_code=409)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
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


@app.post("/approvals/{approval_id}/refresh")
def refresh_approval_route(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    try:
        replacement = refresh_approval(db, approval_id, actor)
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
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


@app.post("/approvals/{approval_id}/reconcile")
def reconcile_approval_route(
    approval_id: int,
    request: Request,
    outcome: str = Form(...),
    explanation: str = Form(...),
    reference: str = Form(""),
    scenario_id: int | None = Form(None),
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not valid_text_fields(outcome, explanation, reference):
        raise HTTPException(422, "Invalid reconciliation fields")
    try:
        reconcile_approval_execution(
            db,
            approval_id,
            outcome,
            explanation,
            reference,
            actor,
            synthetic=settings.preview_mode,
        )
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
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


@app.post("/approvals/{approval_id}/retry")
def retry(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(review_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    try:
        queue_approval_retry(db, approval_id, actor)
    except LookupError:
        raise HTTPException(404) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    suffix, _ = record_navigation(request.query_params, "approval")
    return RedirectResponse(f"/approvals/{approval_id}{suffix}", status_code=303)


@app.post("/approvals/{approval_id}/preview-run")
def preview_run(
    approval_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not settings.preview_mode:
        raise HTTPException(404)
    approval = db.get(Approval, approval_id)
    if not approval:
        raise HTTPException(404)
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


async def webhook_body(request: Request):
    return await request.body()


def acknowledge_existing_delivery(db, existing, *, shop, topic, event_id, payload):
    """A repeated delivery ID is an acknowledgement only for the same stored input."""
    try:
        same_payload = minimized_order_payload(existing.payload) == payload
    except (ValueError, TypeError, UnicodeError):
        same_payload = False
    if (
        existing.shop_domain.lower() != shop
        or existing.topic != topic
        or not same_payload
        or (existing.event_id and event_id and existing.event_id != event_id)
    ):
        audit(
            db, "delivery", existing.id, "delivery_id_conflict", correlation_id=existing.webhook_id
        )
        db.commit()
        raise HTTPException(409, "Delivery ID already associated with different order input")
    audit(
        db,
        "delivery",
        existing.id,
        "duplicate_delivery_ignored",
        correlation_id=existing.webhook_id,
    )
    db.commit()
    return JSONResponse({"received": True, "duplicate": True}, status_code=200)


@app.post("/webhooks/shopify/orders")
def shopify_order(
    request: Request, raw: bytes = Depends(webhook_body), db: Session = Depends(get_db)
):
    # Database operations run in the sync worker pool, not on the ASGI event loop.
    if not verify_shopify(raw, request.headers.get("x-shopify-hmac-sha256")):
        raise HTTPException(401, "invalid webhook signature")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Order payload must be an object")
    try:
        payload = minimized_order_payload(payload)
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid order fields") from None
    webhook_id = request.headers.get("x-shopify-webhook-id", "")
    topic = request.headers.get("x-shopify-topic", "orders/create")
    shop = request.headers.get("x-shopify-shop-domain")
    if not request.headers.get("x-shopify-webhook-id"):
        raise HTTPException(400, "missing Shopify delivery ID")
    try:
        shop = canonical_shop_domain(shop or "")
    except ValueError:
        raise HTTPException(400, "missing or invalid Shopify shop domain") from None
    if settings.shopify_store_domain and shop.lower() != settings.shopify_store_domain.lower():
        raise HTTPException(403, "unexpected Shopify shop")
    if topic not in ("orders/create", "orders/updated"):
        raise HTTPException(422, "unsupported Shopify topic")
    event_id = request.headers.get("x-shopify-event-id")
    if (
        not valid_text_fields(webhook_id, shop, event_id)
        or len(webhook_id) > 150
        or len(shop) > 255
        or (event_id and len(event_id) > 150)
    ):
        raise HTTPException(422, "Invalid header length")
    shop = shop.lower()
    existing = db.scalar(select(Delivery).where(Delivery.webhook_id == webhook_id))
    if existing:
        return acknowledge_existing_delivery(
            db, existing, shop=shop, topic=topic, event_id=event_id, payload=payload
        )
    delivery = Delivery(
        webhook_id=webhook_id,
        event_id=event_id,
        topic=topic,
        shop_domain=shop,
        payload=payload,
        status="received",
    )
    try:
        db.add(delivery)
        db.flush()
        audit(
            db,
            "delivery",
            delivery.id,
            "delivery_received",
            details={"topic": topic},
            correlation_id=webhook_id,
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(Delivery).where(Delivery.webhook_id == webhook_id))
        if existing:
            return acknowledge_existing_delivery(
                db, existing, shop=shop, topic=topic, event_id=event_id, payload=payload
            )
        raise
    db.refresh(delivery)
    return JSONResponse({"received": True, "delivery_id": delivery.id}, status_code=202)


@app.post("/api/n8n/process-delivery/{delivery_id}")
def n8n_process(
    delivery_id: int,
    x_n8n_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    if not valid_integration_secret(x_n8n_secret, settings.n8n_webhook_secret):
        raise HTTPException(401)
    return process_delivery(db, delivery_id)


@app.post("/api/n8n/process-next")
def n8n_next(
    x_n8n_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
    batch_size: int = Query(1, ge=1, le=5),
):
    if not valid_integration_secret(x_n8n_secret, settings.n8n_webhook_secret):
        raise HTTPException(401)
    return run_batch(db, 1, process_next_delivery, batch_size, "processed")


class Inquiry(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    order_ref: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=320)
    request_key: str | None = Field(default=None, max_length=150)


@app.post("/api/support", status_code=202)
def support_api(
    data: Inquiry,
    x_n8n_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    if not valid_integration_secret(x_n8n_secret, settings.n8n_webhook_secret):
        raise HTTPException(401)
    if not data.message.strip() or not valid_text_fields(
        data.message, data.order_ref, data.email, data.request_key
    ):
        raise HTTPException(422, "Invalid inquiry fields")
    try:
        case = queue_support(
            db, data.message, data.order_ref, data.email, data.request_key, actor="integration"
        )
    except SupportRequestKeyConflict:
        raise HTTPException(
            409, "request_key is already associated with different inquiry details"
        ) from None
    return {"case_id": case.id, "status": case.status}


@app.post("/api/n8n/triage-next")
def triage_next(
    x_n8n_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
    batch_size: int = Query(1, ge=1, le=5),
    mock_only: bool = Query(False),
):
    if not valid_integration_secret(x_n8n_secret, settings.n8n_webhook_secret):
        raise HTTPException(401)
    # The extra scheduled poll must never increase external AI invocation cadence.
    if mock_only and settings.llm_mode != "mock":
        return {"status": "disabled", "reason": "mock_only"}
    # External AI can take substantially longer than mock triage. Retain the
    # existing single-item behavior there until a separate capacity test.
    return run_batch(
        db,
        2,
        process_next_support,
        batch_size if settings.llm_mode == "mock" else 1,
        "needs_review",
    )


@app.post("/cases/{case_id}/retry")
def retry_case(
    case_id: int,
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(support_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    case = db.scalar(select(Case).where(Case.id == case_id).with_for_update())
    if not case:
        raise HTTPException(404)
    if case.status not in ("failed", "exhausted"):
        raise HTTPException(409, "Case is not retryable")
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


@app.get("/support", response_class=HTMLResponse)
def support_form(request: Request, actor=Depends(support_operator)):
    return templates.TemplateResponse(
        request,
        "support.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "mock": True,
            "llm": settings.llm_mode,
            "request_key": uuid.uuid4().hex,
            "title": "New inquiry",
        },
    )


@app.post("/support")
def support_submit(
    request: Request,
    message: str = Form(...),
    order_ref: str = Form(""),
    email: str = Form(""),
    request_key: str = Form(...),
    csrf_token: str = Form(...),
    actor=Depends(support_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if (
        not message.strip()
        or not valid_text_fields(message, order_ref, email, request_key)
        or len(message) > 5000
        or len(order_ref) > 100
        or len(email) > 320
        or len(request_key) > 150
    ):
        raise HTTPException(422, "Check the inquiry fields")
    try:
        case = queue_support(
            db, message, order_ref or None, email or None, request_key=request_key, actor=actor
        )
    except SupportRequestKeyConflict:
        raise HTTPException(
            409, "This request key is already associated with different inquiry details."
        ) from None
    return RedirectResponse(f"/cases/{case.id}", status_code=303)


@app.post("/api/demo/order")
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


@app.post("/api/n8n/delayed-exceptions")
def scan_delayed(x_n8n_secret: str | None = Header(default=None), db: Session = Depends(get_db)):
    if not valid_integration_secret(x_n8n_secret, settings.n8n_webhook_secret):
        raise HTTPException(401)
    scanned, new_exceptions, delayed_scan_has_more = scan_delayed_orders(db)
    # Select candidates without row locks: execute_approved acquires the shared
    # subject advisory lock before locking any revision, keeping the lock order
    # consistent with decision, refresh, and manual retry requests.
    pending = db.scalars(
        select(Approval)
        .where(
            Approval.status == "approved",
            Approval.execution_status.in_(["queued", "retryable"]),
            or_(Approval.next_attempt_at.is_(None), Approval.next_attempt_at <= utcnow()),
        )
        .order_by(Approval.id)
        .limit(20)
    ).all()
    action_outcomes = {
        "succeeded": 0,
        "retryable": 0,
        "exhausted": 0,
        "ambiguous": 0,
        "evidence_changed": 0,
        "invalid_action": 0,
    }
    for approval in pending:
        execute_approved(db, approval)
        if approval.execution_status in action_outcomes:
            action_outcomes[approval.execution_status] += 1
    db.commit()
    return heartbeat(
        db,
        3,
        {
            "open_delayed_orders": scanned,
            "new_exceptions": new_exceptions,
            "delayed_scan_has_more": delayed_scan_has_more,
            "actions_processed": len(pending),
            "action_outcomes": action_outcomes,
        },
        completed=bool(new_exceptions or action_outcomes["succeeded"]),
        failed=any(
            action_outcomes[state]
            for state in (
                "retryable",
                "exhausted",
                "ambiguous",
                "evidence_changed",
                "invalid_action",
            )
        ),
    )


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    if not request.url.path.startswith(
        ("/api/", "/webhooks/")
    ) and "text/html" in request.headers.get("accept", ""):
        if exc.status_code == 401:
            return RedirectResponse("/login", 303)
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "title": str(exc.status_code),
                "message": str(exc.detail),
                "actor": getattr(request.state, "operator_name", None),
                "csrf": csrf(request),
            },
            status_code=exc.status_code,
            headers=exc.headers,
        )
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(DatabaseTimeout)
@app.exception_handler(OperationalError)
async def database_error(request, exc):
    # Never expose connection strings, SQL parameters or customer records.
    log.warning(
        json.dumps(
            {
                "event": "database_unavailable",
                "correlation_id": getattr(request.state, "correlation_id", None),
            }
        )
    )
    return await http_error(
        request,
        HTTPException(
            503, "Database temporarily unavailable. Try again later.", headers={"Retry-After": "5"}
        ),
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    if not request.url.path.startswith(
        ("/api/", "/webhooks/")
    ) and "text/html" in request.headers.get("accept", ""):
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "title": "Check your input",
                "message": "A required field is missing or invalid. Go back and check the form.",
                "actor": getattr(request.state, "operator_name", None),
                "csrf": csrf(request),
            },
            status_code=422,
        )
    return JSONResponse(
        {"detail": [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]},
        status_code=422,
    )


@app.middleware("http")
async def request_log(request, call_next):
    correlation = str(uuid.uuid4())
    started = time.monotonic()
    request.state.correlation_id = correlation
    try:
        response = await call_next(request)
    except Exception as exc:
        if (
            not settings.managed_identity
            or os.environ.get("POPIFY_ENV", "production").lower() != "production"
        ):
            raise
        # Do not let production ASGI exception logging expose request values,
        # SQL parameters or integration payloads. Preserve type and trace ID.
        log.error(
            json.dumps(
                {
                    "event": "unexpected_request_failure",
                    "correlation_id": correlation,
                    "error_type": type(exc).__name__,
                }
            )
        )
        message = "The request could not be completed. Check its recorded state before retrying."
        if not request.url.path.startswith(
            ("/api/", "/webhooks/")
        ) and "text/html" in request.headers.get("accept", ""):
            response = templates.TemplateResponse(
                request,
                "error.html",
                {
                    "request": request,
                    "title": "Request unavailable",
                    "message": message,
                    "actor": None,
                    "correlation_id": correlation,
                },
                status_code=500,
            )
        else:
            response = JSONResponse({"detail": message}, status_code=500)
    response.headers["X-Correlation-ID"] = correlation
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "no-store"
    if (
        settings.managed_identity
        and os.environ.get("POPIFY_ENV", "production").lower() == "production"
    ):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    log.info(
        json.dumps(
            {
                "event": "http_request",
                "correlation_id": correlation,
                "method": request.method,
                "route": getattr(request.scope.get("route"), "path", "unmatched"),
                "status": response.status_code,
                "duration_ms": round((time.monotonic() - started) * 1000),
            }
        )
    )
    return response


app.mount("/static", StaticFiles(directory="app/static"), name="static")
