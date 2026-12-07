"""Best-effort n8n wake-up notices after durable enqueue."""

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

_lock = threading.Lock()
_last_notice: dict[str, float] = {}
_in_flight: set[str] = set()

for _kind in PATHS:
    for _outcome in ("succeeded", "failed"):
        inc_counter("popify_dispatch_attempts_total", 0, kind=_kind, outcome=_outcome)


def reset() -> None:
    with _lock:
        _last_notice.clear()
        _in_flight.clear()


def notify(background: BackgroundTasks, kind: str) -> bool:
    if kind not in PATHS or not settings.n8n_dispatch_enabled or settings.preview_mode:
        return False
    # Optional support notices must not increase the external AI polling cadence.
    if kind == "support" and settings.llm_mode != "mock":
        return False
    now = time.monotonic()
    with _lock:
        last = _last_notice.get(kind)
        if kind in _in_flight or (last is not None and now - last < MIN_INTERVAL_SECONDS):
            return False
        _last_notice[kind] = now
        _in_flight.add(kind)
    background.add_task(_deliver, kind)
    return True


def _deliver(kind: str) -> None:
    try:
        _post(kind)
    finally:
        with _lock:
            _in_flight.discard(kind)


def _post(kind: str) -> None:
    url = f"{settings.n8n_base_url}/webhook/commerceops/{PATHS[kind]}"
    try:
        response = httpx.post(
            url,
            json={"event": "work_available", "kind": kind},
            timeout=2.0,
        )
        response.raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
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
