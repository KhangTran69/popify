"""Health, readiness and operational status endpoints."""

import contextlib

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, configure_monitor_transaction, get_db
from app.metrics import render as render_process_metrics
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
)
from app.observability import PROM_CONTENT_TYPE
from app.observability import render_metrics as render_database_metrics
from app.operations import operational_snapshot
from app.routes.deps import csrf, operator
from app.schema import ledger_is_current
from app.templating import templates

router = APIRouter()


def _metrics_session(request: Request):
    """Open the configured session lazily so /metrics still works without a database."""
    provider = request.app.dependency_overrides.get(get_db, SessionLocal)
    try:
        opened = provider()
    except Exception:  # noqa: BLE001 - a scrape must survive a database outage
        yield None
        return
    if isinstance(opened, Session):
        try:
            yield opened
        finally:
            opened.close()
        return
    try:
        session = next(opened)
    except Exception:  # noqa: BLE001 - a scrape must survive a database outage
        yield None
        return
    try:
        yield session
    finally:
        with contextlib.suppress(StopIteration):
            next(opened)


@router.get("/metrics")
def metrics(request: Request, db=Depends(_metrics_session)):
    """Prometheus scrape endpoint; aggregates only, no request identifiers."""
    body = render_process_metrics()
    database_metrics = ""
    if db is not None:
        # Process metrics remain available during a database outage.
        with contextlib.suppress(Exception):
            configure_monitor_transaction(db)
            database_metrics = render_database_metrics(db)
    body += "# TYPE popify_database_metrics_available gauge\n"
    body += f"popify_database_metrics_available {int(bool(database_metrics))}\n"
    body += database_metrics
    return Response(content=body, media_type=PROM_CONTENT_TYPE)


@router.get("/health")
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


@router.get("/live")
def liveness():
    return {"status": "ok"}


@router.get("/ready")
def readiness(db: Session = Depends(get_db)):
    try:
        configure_monitor_transaction(db)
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
            for identity_model in (OperatorAccount, OperatorSession, LoginBucket):
                db.execute(select(identity_model).limit(0))
            if not db.scalar(
                select(OperatorAccount.id)
                .where(OperatorAccount.active.is_(True), OperatorAccount.role == "admin")
                .limit(1)
            ):
                return JSONResponse({"status": "not_ready"}, status_code=503)
        if settings.require_restricted_runtime:
            # Perform this last: the grant verifier uses a transaction-local
            # catalog search path. Never repair grants during a health request.
            from scripts.runtime_role import verify_current_runtime_role

            verify_current_runtime_role(db.connection())
    except Exception:  # noqa: BLE001 - readiness fails closed without exposing internals
        return JSONResponse({"status": "not_ready"}, status_code=503)
    return {"status": "ready"}


@router.get("/api/ops/status")
def operational_status(actor=Depends(operator), db: Session = Depends(get_db)):
    return operational_snapshot(db, preview=settings.preview_mode)


@router.get("/operations", response_class=HTMLResponse)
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
