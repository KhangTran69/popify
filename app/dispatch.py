"""Best-effort n8n wake-up notices after durable enqueue."""

import json
import logging
import threading
import time

import httpx
from starlette.background import BackgroundTasks

from app.config import settings

log = logging.getLogger("commerceops")

PATHS = {"orders": "orders/process", "support": "support/triage", "approvals": "exceptions/scan"}
MIN_INTERVAL_SECONDS = 2.0

_lock = threading.Lock()
_last_notice: dict[str, float] = {}


def reset() -> None:
    with _lock:
        _last_notice.clear()


def notify(background: BackgroundTasks, kind: str) -> bool:
    if kind not in PATHS or not settings.n8n_dispatch_enabled or settings.preview_mode:
        return False
    now = time.monotonic()
    with _lock:
        last = _last_notice.get(kind)
        if last is not None and now - last < MIN_INTERVAL_SECONDS:
            return False
        _last_notice[kind] = now
    background.add_task(_post, kind)
    return True


def _post(kind: str) -> None:
    url = f"{settings.n8n_base_url}/webhook/commerceops/{PATHS[kind]}"
    try:
        response = httpx.post(
            url,
            json={"event": "work_available", "kind": kind},
            timeout=2.0,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning(
            json.dumps(
                {
                    "event": "workflow_dispatch_failed",
                    "kind": kind,
                    "error_type": type(exc).__name__,
                }
            )
        )
