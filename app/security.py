"""Request boundary protections shared by the operator and integration APIs."""

import asyncio
import re
import secrets
import threading
from ipaddress import ip_address, ip_network

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.config import settings
from app.intake_timing import mark_scope
from app.metrics import record_admission_active, record_admission_rejection

WEBHOOK_BODY_LIMIT = 1_000_000
FORM_API_BODY_LIMIT = 128 * 1024
MAX_CONCURRENT_MUTATIONS = 64
MAX_CONCURRENT_LOGINS = 4
RESERVED_WORKER_MUTATIONS = 4
WORKER_CLASSES = ("orders", "support", "approvals")
MAX_CONCURRENT_WORKER_CLASS = 16
BODY_TIMEOUT_SECONDS = 15


def secure_equal(left: str, right: str) -> bool:
    """Compare UTF-8 text without raising for non-ASCII or invalid Unicode."""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    try:
        return secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except UnicodeError:
        return False


def valid_integration_secret(candidate: str | None, configured: str) -> bool:
    return bool(configured and candidate and secure_equal(candidate, configured))


def valid_worker_header(values: list[str] | None) -> bool:
    return bool(
        values
        and len(values) == 1
        and valid_integration_secret(values[0], settings.n8n_webhook_secret)
    )


def worker_class(path: str) -> str | None:
    if path == "/api/n8n/process-next" or re.fullmatch(r"/api/n8n/process-delivery/[0-9]+", path):
        return "orders"
    if path == "/api/n8n/triage-next":
        return "support"
    if path == "/api/n8n/delayed-exceptions":
        return "approvals"
    return None


def trusted_client_address(request) -> str:
    """Return one gateway-observed address, trusting forwarding only from configured proxies."""
    direct = request.client.host if request.client is not None else "unknown"
    if not settings.trusted_proxy_cidrs:
        return direct
    try:
        peer = ip_address(direct)
        trusted = any(
            peer in ip_network(value, strict=True)
            for value in settings.trusted_proxy_cidrs.split(",")
        )
    except ValueError:
        return "invalid-client-address"
    if not trusted:
        return str(peer)
    values = request.headers.getlist("x-forwarded-for")
    if len(values) != 1:
        return "invalid-forwarded-client"
    chain = [value.strip() for value in values[0].split(",")]
    if len(chain) != 1 or not chain[0]:
        return "invalid-forwarded-client"
    try:
        forwarded = ip_address(chain[0])
    except ValueError:
        return "invalid-forwarded-client"
    if forwarded.is_unspecified or forwarded.is_multicast:
        return "invalid-forwarded-client"
    return str(forwarded)


def admission_response(scope, reason, status, detail, headers=None):
    path = scope["path"]
    kind = (
        "login"
        if path == "/login"
        else "orders"
        if path == "/webhooks/shopify/orders"
        else "support"
        if path == "/api/support"
        else "worker"
        if path.startswith("/api/n8n/")
        else "other"
    )
    record_admission_rejection(kind, reason)
    request = Request(scope)
    if not path.startswith(("/api/", "/webhooks/")) and "text/html" in request.headers.get(
        "accept", ""
    ):
        # This middleware runs before session authentication. Do not render
        # operator state, submitted content, or a mutation-replay link.
        from app.templating import templates

        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "title": "Request not accepted",
                "message": detail + ". No form action was processed.",
                "return_href": "/login" if path == "/login" else "/",
                "return_label": "Return to sign in" if path == "/login" else "Back to overview",
            },
            status_code=status,
            headers=headers,
        )
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


class RequestBodyLimitMiddleware:
    """Bound mutation bodies before form or JSON parsing, including streamed bodies."""

    def __init__(self, app):
        self.app = app
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_MUTATIONS)
        self._login_slots = threading.BoundedSemaphore(MAX_CONCURRENT_LOGINS)
        self._non_worker_slots = threading.BoundedSemaphore(
            MAX_CONCURRENT_MUTATIONS - RESERVED_WORKER_MUTATIONS
        )
        self._shared_slots = threading.BoundedSemaphore(
            MAX_CONCURRENT_MUTATIONS - len(WORKER_CLASSES)
        )
        self._worker_reserves = {kind: threading.BoundedSemaphore(1) for kind in WORKER_CLASSES}
        # A single class may borrow shared capacity but cannot monopolize it.
        self._worker_slots = {
            kind: threading.BoundedSemaphore(MAX_CONCURRENT_WORKER_CLASS) for kind in WORKER_CLASSES
        }

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH", "DELETE"}:
            return await self.app(scope, receive, send)

        signed_receipt = scope["method"] == "POST" and scope["path"] == "/webhooks/shopify/orders"
        if signed_receipt:
            mark_scope(scope, "admission_entered")
        login = scope["path"] == "/login"
        if login and not self._login_slots.acquire(blocking=False):
            return await admission_response(
                scope,
                "login_capacity",
                503,
                "Sign-in service busy; retry later",
                {"Retry-After": "1"},
            )(scope, receive, send)
        kind = worker_class(scope["path"]) if scope["method"] == "POST" else None
        if kind and not valid_worker_header(Request(scope).headers.getlist("x-n8n-secret")):
            kind = None
        class_slot = self._worker_slots[kind] if kind else self._non_worker_slots
        class_acquired = False
        capacity_slot = None
        try:
            class_acquired = class_slot.acquire(blocking=False)
            if class_acquired:
                if self._shared_slots.acquire(blocking=False):
                    capacity_slot = self._shared_slots
                elif kind and self._worker_reserves[kind].acquire(blocking=False):
                    capacity_slot = self._worker_reserves[kind]
            if capacity_slot is None or not self._slots.acquire(blocking=False):
                return await admission_response(
                    scope,
                    "mutation_capacity",
                    503,
                    "Service busy; retry later",
                    {"Retry-After": "1"},
                )(scope, receive, send)
            record_admission_active(kind or "ordinary", 1)
            try:
                if signed_receipt:
                    mark_scope(scope, "admission_granted")
                return await self._bounded_request(scope, receive, send)
            finally:
                record_admission_active(kind or "ordinary", -1)
                self._slots.release()
        finally:
            if capacity_slot is not None:
                capacity_slot.release()
            if class_acquired:
                class_slot.release()
            if login:
                self._login_slots.release()

    async def _bounded_request(self, scope, receive, send):
        limit = (
            WEBHOOK_BODY_LIMIT
            if scope["path"] == "/webhooks/shopify/orders"
            else FORM_API_BODY_LIMIT
        )

        async def reject(reason, status, detail):
            await admission_response(scope, reason, status, detail)(scope, receive, send)

        lengths = [
            value for name, value in scope.get("headers", []) if name.lower() == b"content-length"
        ]
        if lengths:
            if len(lengths) != 1 or not lengths[0].isdigit() or len(lengths[0]) > 20:
                return await reject("invalid_length", 400, "Invalid Content-Length")
            if int(lengths[0]) > limit:
                return await reject("body_size", 413, "Request body exceeds the allowed size")

        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    if message["type"] != "http.request":
                        continue
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > limit:
                        return await reject(
                            "body_size", 413, "Request body exceeds the allowed size"
                        )
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            return await reject("body_timeout", 408, "Request body timed out")

        # Replay the exact bytes; signed webhook verification must see the original body.
        buffered = bytes(body)
        del body
        signed_receipt = scope["method"] == "POST" and scope["path"] == "/webhooks/shopify/orders"
        if signed_receipt:
            mark_scope(scope, "body_buffered")
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                if signed_receipt:
                    mark_scope(scope, "body_replayed")
                return {"type": "http.request", "body": buffered, "more_body": False}
            return await receive()

        return await self.app(scope, replay, send)
