from app import main

PINNED_ROUTES = [
    ("GET", "/"),
    ("GET", "/api/ops/status"),
    ("GET", "/approvals/{approval_id}"),
    ("GET", "/cases/{case_id}"),
    ("GET", "/deliveries/{delivery_id}"),
    ("GET", "/demo"),
    ("GET", "/demo/scenarios/{approval_id}"),
    ("GET", "/demo/{delivery_id}"),
    ("GET", "/health"),
    ("GET", "/live"),
    ("GET", "/login"),
    ("GET", "/metrics"),
    ("GET", "/operations"),
    ("GET", "/operators"),
    ("GET", "/orders/{order_id}"),
    ("GET", "/queues/{section}"),
    ("GET", "/ready"),
    ("GET", "/recovery"),
    ("GET", "/support"),
    ("POST", "/api/demo/order"),
    ("POST", "/api/n8n/delayed-exceptions"),
    ("POST", "/api/n8n/process-delivery/{delivery_id}"),
    ("POST", "/api/n8n/process-next"),
    ("POST", "/api/n8n/triage-next"),
    ("POST", "/api/support"),
    ("POST", "/approvals/{approval_id}/decision"),
    ("POST", "/approvals/{approval_id}/preview-run"),
    ("POST", "/approvals/{approval_id}/reconcile"),
    ("POST", "/approvals/{approval_id}/refresh"),
    ("POST", "/approvals/{approval_id}/retry"),
    ("POST", "/cases/{case_id}/retry"),
    ("POST", "/deliveries/{delivery_id}/retry"),
    ("POST", "/demo/preview/scenarios"),
    ("POST", "/demo/start"),
    ("POST", "/demo/{delivery_id}/run/{phase}"),
    ("POST", "/demo/{delivery_id}/support"),
    ("POST", "/login"),
    ("POST", "/logout"),
    ("POST", "/operators/{username}"),
    ("POST", "/support"),
    ("POST", "/webhooks/shopify/orders"),
]


def test_route_inventory_is_stable():
    known = {"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}

    def _routes():
        for route in main.app.routes:
            if route.__class__.__name__ == "_IncludedRouter":
                yield from route.original_router.routes
            else:
                yield route

    actual = sorted(
        (method, route.path)
        for route in _routes()
        for method in (getattr(route, "methods", None) or [])
        if route.path not in known
    )
    assert actual == sorted(PINNED_ROUTES)
