"""Application assembly: lifespan, middleware, handlers and routers."""

import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from sqlalchemy.orm import configure_mappers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings, validate_runtime_configuration
from app.db import engine
from app.intake_timing import phase_durations
from app.integrations import verify_shopify  # noqa: F401 - historical public compatibility export
from app.metrics import normalized_method, record_request
from app.routes import accounts, console, demo, health, integrations
from app.routes.deps import csrf
from app.schema import ledger_is_current
from app.security import RequestBodyLimitMiddleware
from app.templating import templates


class JsonLogFormatter(logging.Formatter):
    """Emit every log record as one JSON line with bounded, safe fields."""

    def format(self, record):
        payload = {
            "event": "log_record",
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, ensure_ascii=False)


def configure_logging():
    environment = os.environ.get("POPIFY_ENV", "production").lower()
    handler = logging.StreamHandler()
    if environment == "production":
        # Structured one-line JSON keeps external log ingestion reliable.
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


configure_logging()
log = logging.getLogger("commerceops")


@asynccontextmanager
async def lifespan(app):
    validate_runtime_configuration(settings, engine.dialect.name, os.environ)
    with engine.connect() as connection:
        if settings.require_restricted_runtime:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
        connection.execute(select(1))
        if (
            settings.managed_identity
            and not settings.preview_mode
            and engine.dialect.name == "postgresql"
        ):
            try:
                current = ledger_is_current(connection)
            except SQLAlchemyError:
                raise RuntimeError(
                    "Cannot verify the database migration ledger at API startup."
                ) from None
            if not current:
                raise RuntimeError(
                    "Database migration ledger does not match the application bundle."
                )
        if settings.require_restricted_runtime:
            from scripts.runtime_role import verify_current_runtime_role

            try:
                verify_current_runtime_role(connection)
            except (SQLAlchemyError, RuntimeError, ValueError):
                raise RuntimeError(
                    "Cannot verify restricted database runtime login at API startup."
                ) from None
    # Resolve ORM mappings before readiness, not on the first signed receipt.
    # No synthetic receipt, extra write, or workload warm-up is performed.
    configure_mappers()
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


app.include_router(health.router)
app.include_router(accounts.router)
app.include_router(console.router)
app.include_router(demo.router)
app.include_router(integrations.router)


@app.exception_handler(StarletteHTTPException)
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
    route = getattr(request.scope.get("route"), "path", "unmatched")
    completed = time.monotonic()
    duration_ms = (completed - started) * 1000
    record_request(request.method, route, response.status_code, duration_ms)
    entry = {
        "event": "http_request",
        "correlation_id": correlation,
        "method": normalized_method(request.method),
        "route": route,
        "status": response.status_code,
        "duration_ms": round(duration_ms),
    }
    if (
        request.method == "POST"
        and route == "/webhooks/shopify/orders"
        and response.status_code == 202
    ):
        entry["webhook_phases_ms"] = phase_durations(
            started, completed, getattr(request.state, "webhook_timing", None)
        )
    log.info(json.dumps(entry))
    return response


app.mount("/static", StaticFiles(directory="app/static"), name="static")
