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
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeout
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.db import engine
from app.integrations import verify_shopify  # noqa: F401 - historical public compatibility export
from app.metrics import record_request
from app.routes import accounts, console, demo, health, integrations
from app.routes.deps import csrf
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
    environment = os.environ.get("POPIFY_ENV", "production").lower()
    if not settings.preview_mode and environment not in {"development", "production"}:
        raise RuntimeError("POPIFY_ENV must be development or production.")
    if not settings.preview_mode and settings.api_replicas != 1:
        raise RuntimeError(
            "POPIFY_API_REPLICAS must be 1: in-process mutation limits are not shared across replicas."
        )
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


app.include_router(health.router)
app.include_router(accounts.router)
app.include_router(console.router)
app.include_router(demo.router)
app.include_router(integrations.router)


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
    route = getattr(request.scope.get("route"), "path", "unmatched")
    duration_ms = round((time.monotonic() - started) * 1000)
    record_request(request.method, route, response.status_code, duration_ms)
    log.info(
        json.dumps(
            {
                "event": "http_request",
                "correlation_id": correlation,
                "method": request.method,
                "route": route,
                "status": response.status_code,
                "duration_ms": duration_ms,
            }
        )
    )
    return response


app.mount("/static", StaticFiles(directory="app/static"), name="static")
