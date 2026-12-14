"""Best-effort n8n wake-up notices after durable enqueue."""

import asyncio
import json
import logging
import threading
import time

import httpx
from starlette.background import BackgroundTasks

from app.config import settings
from app.metrics import inc_counter

log = logging.getLogger("commerceops")

PATHS = {"orders": "orders/process", "support": "support/triage", "approvals": "exceptions/scan"}
MIN_INTERVAL_SECONDS = 2.0
PENDING_LEASE_SECONDS = 30.0
DISPATCH_TIMEOUT_SECONDS = 2.0

_lock = threading.Lock()
_last_notice: dict[str, float] = {}
_pending: dict[str, tuple[float, object]] = {}
_in_flight: set[str] = set()
_trailing: set[str] = set()

for _kind in PATHS:
    for _outcome in ("succeeded", "failed"):
        inc_counter("popify_dispatch_attempts_total", 0, kind=_kind, outcome=_outcome)


def reset() -> None:
    with _lock:
        _last_notice.clear()
        _pending.clear()
        _in_flight.clear()
        _trailing.clear()


def notify(background: BackgroundTasks, kind: str) -> bool:
    if kind not in PATHS or not settings.n8n_dispatch_enabled or settings.preview_mode:
        return False
    # Optional support notices must not increase the external AI polling cadence.
    if kind == "support" and settings.llm_mode != "mock":
        return False
    now = time.monotonic()
    with _lock:
        last = _last_notice.get(kind)
        pending = _pending.get(kind)
        if kind in _in_flight:
            # A durable enqueue during a notice may not be seen by its worker.
            # Retain one bounded trailing hint, not one task per arrival.
            _trailing.add(kind)
            return False
        if last is not None and now - last < MIN_INTERVAL_SECONDS:
            return False
        if pending is not None and now - pending[0] < PENDING_LEASE_SECONDS:
            return False
        token = object()
        _last_notice[kind] = now
        _pending[kind] = (now, token)
    background.add_task(_deliver, kind, token)
    return True


async def _deliver(kind: str, token: object) -> None:
    with _lock:
        pending = _pending.get(kind)
        if pending is None or pending[1] is not token:
            return
        del _pending[kind]
        _in_flight.add(kind)
        _last_notice[kind] = time.monotonic()
    try:
        await _post(kind)
        with _lock:
            trailing = kind in _trailing
            _trailing.discard(kind)
            delay = max(0.0, MIN_INTERVAL_SECONDS - (time.monotonic() - _last_notice[kind]))
        if trailing:
            if delay:
                await asyncio.sleep(delay)
            with _lock:
                _last_notice[kind] = time.monotonic()
            await _post(kind)
        # Arrivals during the one follow-up rely on the durable scheduler.
        # A continuous burst cannot extend one response task indefinitely.
    finally:
        with _lock:
            _trailing.discard(kind)
            _in_flight.discard(kind)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=DISPATCH_TIMEOUT_SECONDS, trust_env=False, follow_redirects=False
    )


async def _post(kind: str) -> None:
    url = f"{settings.n8n_base_url}/webhook/commerceops/{PATHS[kind]}"
    try:
        # One total deadline, including connect and response headers. The notice
        # does not need the response body and must not occupy a sync worker.
        async with (
            asyncio.timeout(DISPATCH_TIMEOUT_SECONDS),
            _client() as client,
            client.stream("POST", url, json={"event": "work_available", "kind": kind}) as response,
        ):
            response.raise_for_status()
    except (TimeoutError, httpx.HTTPError, httpx.InvalidURL) as exc:
        inc_counter("popify_dispatch_attempts_total", kind=kind, outcome="failed")
        log.warning(
            json.dumps(
                {
                    "event": "workflow_dispatch_failed",
                    "kind": kind,
                    "error_type": type(exc).__name__,
                }
            )
        )
    else:
        inc_counter("popify_dispatch_attempts_total", kind=kind, outcome="succeeded")
