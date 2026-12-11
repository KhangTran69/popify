"""Regression tests for rejected requests and safe failure responses."""

import asyncio
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import main
from app.config import settings
from app.db import get_db
from app.integrations import verify_shopify
from app.routes import accounts as accounts_module
from app.security import (
    FORM_API_BODY_LIMIT,
    WEBHOOK_BODY_LIMIT,
    RequestBodyLimitMiddleware,
    secure_equal,
    valid_integration_secret,
)


def test_unicode_comparisons_and_empty_integration_secret(monkeypatch):
    assert secure_equal("café", "café")
    assert not secure_equal("café", "cafe")
    assert not secure_equal("\ud800", "bad")
    assert not valid_integration_secret(None, "")
    assert not valid_integration_secret("", "")
    assert not valid_integration_secret("é", "secret")
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    assert not verify_shopify(b"{}", "é")


@pytest.fixture
def boundary_client(monkeypatch):
    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(accounts_module, "_LOGIN_ATTEMPTS", {})

    # Rejected requests should never need database operations.
    def no_database():
        yield object()

    monkeypatch.setitem(main.app.dependency_overrides, get_db, no_database)
    return TestClient(main.app, follow_redirects=False)


def token(client):
    return re.search(r'name="csrf_token" value="([^"]+)', client.get("/login").text).group(1)


def test_unicode_login_and_csrf_are_controlled_errors(boundary_client):
    client = boundary_client
    assert (
        client.post(
            "/login",
            data={
                "username": "未知",
                "password": "秘密",
                "csrf_token": token(client),
            },
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/login",
            data={
                "username": settings.operator_username,
                "password": settings.operator_password,
                "csrf_token": "é",
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/login",
            data={
                "username": settings.operator_username,
                "password": settings.operator_password,
                "csrf_token": token(client),
            },
        ).status_code
        == 303
    )


def test_empty_worker_secret_does_not_authenticate(boundary_client, monkeypatch):
    monkeypatch.setattr(settings, "n8n_webhook_secret", "")
    assert boundary_client.post("/api/n8n/process-next").status_code == 401
    assert boundary_client.post("/api/support", json={"message": "test"}).status_code == 401


def test_oversize_requests_fail_before_parsing(boundary_client):
    for path, limit in [
        ("/login", FORM_API_BODY_LIMIT),
        ("/api/support", FORM_API_BODY_LIMIT),
        ("/webhooks/shopify/orders", WEBHOOK_BODY_LIMIT),
    ]:
        response = boundary_client.post(path, content=b"x" * (limit + 1))
        assert response.status_code == 413
        assert response.headers["x-correlation-id"]
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize(
    "path,limit",
    [
        ("/api/support", FORM_API_BODY_LIMIT),
        ("/webhooks/shopify/orders", WEBHOOK_BODY_LIMIT),
    ],
)
@pytest.mark.parametrize("overflow", [False, True])
def test_streamed_body_limit_and_exact_replay(path, limit, overflow):
    first = b"a" * (limit - 1)
    last = b"bc" if overflow else b"b"
    received = []
    responses = []
    messages = iter(
        [
            {"type": "http.request", "body": first, "more_body": True},
            {"type": "http.request", "body": last, "more_body": False},
        ]
    )

    async def receive():
        return next(messages)

    async def send(message):
        responses.append(message)

    async def downstream(scope, receive, send):
        received.append((await receive())["body"])
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    scope = {"type": "http", "method": "POST", "path": path, "headers": []}
    asyncio.run(RequestBodyLimitMiddleware(downstream)(scope, receive, send))
    if overflow:
        assert responses[0]["status"] == 413
        assert not received
    else:
        assert responses[0]["status"] == 204
        assert received == [first + last]


def test_database_failure_has_safe_response(monkeypatch, boundary_client):
    def unavailable():
        raise OperationalError(
            "private SQL", {"secret": "customer data"}, Exception("private connection")
        )

    monkeypatch.setitem(main.app.dependency_overrides, get_db, unavailable)
    response = boundary_client.post(
        "/api/n8n/process-next",
        headers={
            "X-N8N-Secret": settings.n8n_webhook_secret,
        },
    )
    assert response.status_code == 503
    assert "customer data" not in response.text
    assert "private SQL" not in response.text
    assert response.headers["x-correlation-id"]


def test_stale_operator_session_is_rejected(boundary_client, monkeypatch):
    client = boundary_client
    assert (
        client.post(
            "/login",
            data={
                "username": settings.operator_username,
                "password": settings.operator_password,
                "csrf_token": token(client),
            },
        ).status_code
        == 303
    )
    monkeypatch.setattr(settings, "operator_username", "replacement-operator")
    assert client.get("/support").status_code == 401


def test_body_timeout_and_capacity_rejection(monkeypatch):
    from app import security

    responses = []

    async def receive():
        await asyncio.sleep(1)
        return {"type": "http.request", "body": b"x", "more_body": False}

    async def send(message):
        responses.append(message)

    async def downstream(scope, receive, send):
        raise AssertionError("Rejected request reached downstream")

    scope = {"type": "http", "method": "POST", "path": "/login", "headers": []}
    middleware = RequestBodyLimitMiddleware(downstream)
    monkeypatch.setattr(security, "BODY_TIMEOUT_SECONDS", 0.001)
    asyncio.run(middleware(scope, receive, send))
    assert responses[0]["status"] == 408
    responses.clear()
    for _ in range(security.MAX_CONCURRENT_MUTATIONS):
        assert middleware._slots.acquire(blocking=False)
    try:
        asyncio.run(middleware(scope, receive, send))
        assert responses[0]["status"] == 503
        assert (b"retry-after", b"1") in responses[0]["headers"]
    finally:
        for _ in range(security.MAX_CONCURRENT_MUTATIONS):
            middleware._slots.release()


def test_login_capacity_preserves_other_mutations():
    from app.security import MAX_CONCURRENT_LOGINS

    responses = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        responses.append(message)

    async def downstream(scope, receive, send):
        assert (await receive())["body"] == b"{}"
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = RequestBodyLimitMiddleware(downstream)
    for _ in range(MAX_CONCURRENT_LOGINS):
        assert middleware._login_slots.acquire(blocking=False)
    try:
        scope = {"type": "http", "method": "POST", "path": "/login", "headers": []}
        asyncio.run(middleware(scope, receive, send))
        assert responses[0]["status"] == 503
        responses.clear()
        asyncio.run(middleware({**scope, "path": "/webhooks/shopify/orders"}, receive, send))
        assert responses[0]["status"] == 204
    finally:
        for _ in range(MAX_CONCURRENT_LOGINS):
            middleware._login_slots.release()


def test_invalid_support_text_rejected_before_database(boundary_client, monkeypatch):
    monkeypatch.setattr(settings, "n8n_webhook_secret", "synthetic-secret")
    response = boundary_client.post(
        "/api/support",
        json={"message": "invalid\x00text"},
        headers={"X-N8N-Secret": "synthetic-secret"},
    )
    assert response.status_code == 422


def test_production_unexpected_failure_is_sanitized(boundary_client, monkeypatch, caplog):
    monkeypatch.setattr(settings, "managed_identity", True)
    monkeypatch.setenv("POPIFY_ENV", "production")

    def broken():
        raise RuntimeError("private synthetic payload must never appear")

    monkeypatch.setitem(main.app.dependency_overrides, get_db, broken)
    response = boundary_client.get("/api/ops/status")
    assert response.status_code == 500
    assert response.headers["x-correlation-id"] and response.headers["cache-control"] == "no-store"
    assert "private synthetic payload" not in response.text
    assert "private synthetic payload" not in caplog.text
    assert "unexpected_request_failure" in caplog.text


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://sibling.example.test"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_managed_cross_origin_forms_fail_even_with_valid_token(
    boundary_client, monkeypatch, headers
):
    monkeypatch.setattr(settings, "managed_identity", True)
    monkeypatch.setattr(settings, "operator_origin", "https://console.example.test")
    response = boundary_client.post(
        "/login",
        headers=headers,
        data={
            "username": "synthetic-admin",
            "password": "synthetic-password",
            "csrf_token": token(boundary_client),
        },
    )
    assert response.status_code == 403


def test_operator_origin_configuration():
    from pydantic import ValidationError

    from app.config import Settings

    assert (
        Settings(_env_file=None, operator_origin="https://localhost:8444").operator_origin
        == "https://localhost:8444"
    )
    assert (
        Settings(_env_file=None, operator_origin="https://EXAMPLE.test:443").operator_origin
        == "https://example.test"
    )
    for value in (
        "http://example.test",
        "https://example.test/path",
        "https://user@example.test",
        "https://example.test:99999",
        "https://example.test?query=1",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, operator_origin=value)


def test_legacy_shopify_verifier_export_is_preserved():
    from app import integrations, services

    assert services.verify_shopify is integrations.verify_shopify
    assert main.verify_shopify is integrations.verify_shopify


def test_admission_error_is_accessible_and_does_not_echo_form(boundary_client):
    from app.metrics import render

    marker = "synthetic-private-form-content"
    prefix = 'popify_admission_rejections_total{kind="login",reason="body_size"} '

    def count():
        return int(
            next(
                line.removeprefix(prefix)
                for line in render().splitlines()
                if line.startswith(prefix)
            )
        )

    before = count()
    response = boundary_client.post(
        "/login",
        content=(marker + "x" * FORM_API_BODY_LIMIT).encode(),
        headers={"Accept": "text/html"},
    )
    assert response.status_code == 413
    assert "text/html" in response.headers["content-type"]
    assert "Request not accepted" in response.text
    assert "data-focus-on-load" in response.text
    assert 'href="/login"' in response.text
    assert "No form action was processed" in response.text
    assert marker not in response.text and marker not in render()
    assert count() == before + 1


def test_router_unknown_and_method_errors_use_html_for_operator_only(boundary_client):
    missing = boundary_client.get("/not-an-operator-route", headers={"Accept": "text/html"})
    assert missing.status_code == 404
    assert "text/html" in missing.headers["content-type"]
    assert "data-focus-on-load" in missing.text
    wrong_method = boundary_client.get("/api/n8n/process-next", headers={"Accept": "text/html"})
    assert wrong_method.status_code == 405
    assert wrong_method.headers["allow"] == "POST"
    assert wrong_method.json() == {"detail": "Method Not Allowed"}


def test_intake_saturation_preserves_authenticated_worker_admission(monkeypatch):
    from app import security

    monkeypatch.setattr(settings, "n8n_webhook_secret", "synthetic-worker-secret")
    responses = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        responses.append(message)

    async def downstream(scope, receive, send):
        assert (await receive())["body"] == b"{}"
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = RequestBodyLimitMiddleware(downstream)
    scope = {"type": "http", "method": "POST", "path": "/api/n8n/process-next", "headers": []}
    valid = (b"x-n8n-secret", b"synthetic-worker-secret")
    ordinary = security.MAX_CONCURRENT_MUTATIONS - security.RESERVED_WORKER_MUTATIONS
    for _ in range(ordinary):
        assert middleware._non_worker_slots.acquire(blocking=False)
        assert middleware._slots.acquire(blocking=False)
    try:
        for headers in ([], [valid, valid], [(b"x-n8n-secret", b"wrong")]):
            responses.clear()
            asyncio.run(middleware({**scope, "headers": headers}, receive, send))
            assert responses[0]["status"] == 503
        responses.clear()
        asyncio.run(middleware({**scope, "headers": [valid]}, receive, send))
        assert responses[0]["status"] == 204
        responses.clear()
        asyncio.run(
            middleware({**scope, "path": "/api/support", "headers": [valid]}, receive, send)
        )
        assert responses[0]["status"] == 503
        for _ in range(security.RESERVED_WORKER_MUTATIONS):
            assert middleware._slots.acquire(blocking=False)
        try:
            responses.clear()
            asyncio.run(middleware({**scope, "headers": [valid]}, receive, send))
            assert responses[0]["status"] == 503
        finally:
            for _ in range(security.RESERVED_WORKER_MUTATIONS):
                middleware._slots.release()
    finally:
        for _ in range(ordinary):
            middleware._slots.release()
            middleware._non_worker_slots.release()
    responses.clear()
    asyncio.run(middleware({**scope, "path": "/api/support"}, receive, send))
    assert responses[0]["status"] == 204


def test_concurrent_admission_reserves_each_worker_class_and_recovers(monkeypatch):
    from app import security

    monkeypatch.setattr(settings, "n8n_webhook_secret", "synthetic-worker-secret")
    paths = {
        "orders": "/api/n8n/process-next",
        "support": "/api/n8n/triage-next",
        "approvals": "/api/n8n/delayed-exceptions",
    }
    valid = (b"x-n8n-secret", b"synthetic-worker-secret")

    async def scenario():
        entered = asyncio.Queue()
        release = asyncio.Event()

        async def downstream(scope, receive, send):
            assert (await receive())["body"] == b"{}"
            await entered.put(scope["path"])
            await release.wait()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        middleware = RequestBodyLimitMiddleware(downstream)

        async def request(path, headers=()):
            messages = []

            async def receive():
                return {"type": "http.request", "body": b"{}", "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {"type": "http", "method": "POST", "path": path, "headers": list(headers)}
            await middleware(scope, receive, send)
            return messages[0]["status"]

        intake = [
            asyncio.create_task(request("/webhooks/shopify/orders"))
            for _ in range(security.MAX_CONCURRENT_MUTATIONS - security.RESERVED_WORKER_MUTATIONS)
        ]
        tasks = list(intake)
        try:
            for _ in intake:
                assert await entered.get() == "/webhooks/shopify/orders"
            for _ in range(2):
                tasks.append(asyncio.create_task(request(paths["orders"], [valid])))
                assert await entered.get() == paths["orders"]
            assert await request(paths["orders"], [valid]) == 503
            assert await request("/api/n8n/unknown", [valid]) == 503
            assert await request(paths["support"], [valid, valid]) == 503
            for kind in ("support", "approvals"):
                tasks.append(asyncio.create_task(request(paths[kind], [valid])))
                assert await entered.get() == paths[kind]
            assert len(tasks) == security.MAX_CONCURRENT_MUTATIONS
            from app.metrics import render

            metrics = render()
            assert 'popify_mutation_admission_active{kind="ordinary"} 60' in metrics
            assert 'popify_mutation_admission_active{kind="orders"} 2' in metrics
            assert 'popify_mutation_admission_active{kind="support"} 1' in metrics
            assert 'popify_mutation_admission_active{kind="approvals"} 1' in metrics
            assert await request(paths["approvals"], [valid]) == 503
            tasks[-1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[-1]
            replacement = asyncio.create_task(request(paths["approvals"], [valid]))
            tasks[-1] = replacement
            assert await entered.get() == paths["approvals"]
            release.set()
            assert await asyncio.gather(*tasks) == [204] * security.MAX_CONCURRENT_MUTATIONS
            assert await request("/api/support") == 204
            assert await request(paths["orders"], [valid]) == 204
            for kind in ("ordinary", *security.WORKER_CLASSES):
                assert f'popify_mutation_admission_active{{kind="{kind}"}} 0' in render()
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
