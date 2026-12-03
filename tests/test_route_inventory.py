from app import main

PINNED_ROUTES = [
    ("GET", "/"),
    ("GET", "/health"),
    ("GET", "/ready"),
    ("GET", "/metrics"),
    ("GET", "/login"),
    ("POST", "/login"),
    ("POST", "/logout"),
    ("GET", "/recovery"),
    ("GET", "/demo"),
    ("POST", "/demo/preview/scenarios"),
    ("GET", "/demo/scenarios/{approval_id}"),
    ("POST", "/demo/start"),
    ("GET", "/demo/{delivery_id}"),
    ("POST", "/demo/{delivery_id}/support"),
    ("POST", "/demo/{delivery_id}/run/{phase}"),
    ("GET", "/queues/{section}"),
    ("GET", "/orders/{order_id}"),
    ("GET", "/cases/{case_id}"),
    ("GET", "/approvals/{approval_id}"),
    ("GET", "/deliveries/{delivery_id}"),
    ("POST", "/deliveries/{delivery_id}/retry"),
    ("POST", "/approvals/{approval_id}/decision"),
    ("POST", "/approvals/{approval_id}/refresh"),
    ("POST", "/approvals/{approval_id}/reconcile"),
    ("POST", "/approvals/{approval_id}/retry"),
    ("POST", "/approvals/{approval_id}/preview-run"),
    ("POST", "/webhooks/shopify/orders"),
    ("POST", "/api/n8n/process-delivery/{delivery_id}"),
    ("POST", "/api/n8n/process-next"),
    ("POST", "/api/support"),
    ("POST", "/api/n8n/triage-next"),
    ("POST", "/cases/{case_id}/retry"),
    ("GET", "/support"),
    ("POST", "/support"),
    ("POST", "/api/demo/order"),
    ("POST", "/api/n8n/delayed-exceptions"),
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
