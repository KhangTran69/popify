import asyncio
import logging

import httpx
import pytest
from starlette.background import BackgroundTasks

from app import dispatch
from app.config import settings
from tests.workflows_common import client, sig


def mock_http(monkeypatch, handler):
    monkeypatch.setattr(
        dispatch, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


@pytest.fixture(autouse=True)
def clean_dispatch():
    dispatch.reset()
    yield
    dispatch.reset()


def test_dispatch_is_off_until_enabled(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", False)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is False


def test_dispatch_debounces_a_burst(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    async def record(kind):
        calls.append(kind)

    monkeypatch.setattr(dispatch, "_post", record)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is True
    assert dispatch.notify(background, "orders") is False
    asyncio.run(background())
    assert calls == ["orders"]


def test_dispatch_failure_is_logged_and_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    def boom(*args, **kwargs):
        raise httpx.ConnectError("n8n down")

    mock_http(monkeypatch, boom)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is True
    with caplog.at_level(logging.WARNING, logger="commerceops"):
        asyncio.run(background())
    assert "workflow_dispatch_failed" in caplog.text


def test_dispatch_http_error_is_logged_and_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    def fail(request):
        return httpx.Response(500, request=request)

    mock_http(monkeypatch, fail)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is True
    with caplog.at_level(logging.WARNING, logger="commerceops"):
        asyncio.run(background())
    assert "workflow_dispatch_failed" in caplog.text
    assert "HTTPStatusError" in caplog.text
    assert "orders" in caplog.text


def test_order_webhook_schedules_one_dispatch(monkeypatch):
    posts = []
    monkeypatch.setattr(settings, "shopify_webhook_secret", "dispatch-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    monkeypatch.setattr(settings, "n8n_base_url", "http://n8n.test")
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    def succeed(request):
        posts.append(str(request.url))
        return httpx.Response(200, request=request)

    mock_http(monkeypatch, succeed)
    monkeypatch.setattr(dispatch, "MIN_INTERVAL_SECONDS", 0.0)
    raw = b'{"id": 77, "name": "#77", "updated_at": "2026-11-01T00:00:00Z"}'
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw, "dispatch-secret"),
        "X-Shopify-Webhook-Id": "dispatch-check",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
    }
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 202
    assert posts == ["http://n8n.test/webhook/commerceops/orders/process"]


def test_dispatch_does_not_overlap_and_releases_after_failure(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(dispatch, "MIN_INTERVAL_SECONDS", 0.0)
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(1)
        raise httpx.InvalidURL("synthetic invalid URL")

    mock_http(monkeypatch, fail)
    first = BackgroundTasks()
    assert dispatch.notify(first, "orders")
    assert not dispatch.notify(BackgroundTasks(), "orders")
    asyncio.run(first())
    second = BackgroundTasks()
    assert dispatch.notify(second, "orders")
    asyncio.run(second())
    assert attempts == [1, 1]


def test_external_ai_support_uses_scheduled_polling_only(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(settings, "llm_mode", "openai")
    assert not dispatch.notify(BackgroundTasks(), "support")


def test_abandoned_background_notice_can_be_replaced(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    now = [100.0]
    calls = []
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: now[0])

    async def record(kind):
        calls.append(kind)

    monkeypatch.setattr(dispatch, "_post", record)
    abandoned = BackgroundTasks()
    assert dispatch.notify(abandoned, "orders")
    now[0] += dispatch.PENDING_LEASE_SECONDS + 1
    replacement = BackgroundTasks()
    assert dispatch.notify(replacement, "orders")
    asyncio.run(abandoned())
    asyncio.run(replacement())
    assert calls == ["orders"]


def test_total_dispatch_deadline_releases_notice_slot(monkeypatch, caplog):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(dispatch, "MIN_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(dispatch, "DISPATCH_TIMEOUT_SECONDS", 0.02)

    async def stall(_request):
        await asyncio.Event().wait()

    mock_http(monkeypatch, stall)
    first = BackgroundTasks()
    assert dispatch.notify(first, "orders")
    with caplog.at_level(logging.WARNING, logger="commerceops"):
        asyncio.run(first())
    assert "TimeoutError" in caplog.text

    mock_http(monkeypatch, lambda request: httpx.Response(200, request=request))
    second = BackgroundTasks()
    assert dispatch.notify(second, "orders")
    asyncio.run(second())


def test_dispatch_does_not_read_response_body(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    class UnneededBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("Dispatch must not consume a workflow response body")
            yield b""  # pragma: no cover

    mock_http(monkeypatch, lambda request: httpx.Response(200, stream=UnneededBody()))
    task = BackgroundTasks()
    assert dispatch.notify(task, "orders")
    asyncio.run(task())
