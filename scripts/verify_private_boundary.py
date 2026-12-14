"""Read-only HTTPS boundary verification for the fixed private loopback staging gateway."""

import argparse
import http.client
import json
import ssl
import sys

# No customer records, credentials, mutations, redirects, or external targets.
EXPECTED = {
    "/live": 200,
    "/ready": 200,
    "/login": 200,
    "/api/ops/status": 401,
    "/api/n8n/process-next": 404,
    "/api/support": 404,
    "/webhooks/shopify/orders": 404,
    "/webhooks%2Fshopify%2Forders": 404,
    "/metrics": 404,
    "/docs": 404,
    "/openapi.json": 404,
    "/demo": 404,
    "/health": 404,
    "/unknown-future-route": 404,
}
MAX_BODY = 256 * 1024


def request(path, context):
    connection = http.client.HTTPSConnection("localhost", 8444, timeout=5, context=context)
    try:
        connection.request("GET", path, headers={"Accept": "application/json"})
        response = connection.getresponse()
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("Unexpected response size")
        return response.status, dict(response.getheaders()), raw
    finally:
        connection.close()


def verify(cafile, *, fetch=request):
    context = ssl.create_default_context(cafile=cafile)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    issues = []
    for path, expected in EXPECTED.items():
        try:
            status, headers, raw = fetch(path, context)
            if status != expected:
                issues.append({"path": path, "issue": "unexpected_status"})
                continue
            if path in ("/live", "/ready"):
                body = json.loads(raw)
                state = "ok" if path == "/live" else "ready"
                if body != {"status": state}:
                    issues.append({"path": path, "issue": "invalid_health_response"})
            if path == "/login":
                headers = {key.lower(): value for key, value in headers.items()}
                csp = headers.get("content-security-policy", "")
                if "script-src 'self'" not in csp or "unsafe-inline" in csp:
                    issues.append({"path": path, "issue": "login_csp"})
        except (OSError, ValueError, http.client.HTTPException):
            issues.append({"path": path, "issue": "unavailable"})
    return {
        "scope": "private_loopback_https_read_only",
        "status": "failed" if issues else "verified",
        "checks": len(EXPECTED),
        "issues": issues,
        "gate_decision": "not_evaluated",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca", required=True)
    parser.add_argument("--confirm-approved-target", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        report = verify(args.ca)
    except (OSError, ValueError):
        report = {"status": "unavailable", "gate_decision": "not_evaluated"}
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "verified" else 2


if __name__ == "__main__":
    sys.exit(main())
