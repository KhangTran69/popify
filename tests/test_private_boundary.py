import ssl

from scripts.verify_private_boundary import EXPECTED, verify


def response(path, context):
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    headers = {"Content-Security-Policy": "default-src 'self'; script-src 'self'"}
    body = b'{"status":"ok"}' if path == "/live" else b'{"status":"ready"}'
    return EXPECTED[path], headers, body


def test_private_boundary_requires_all_read_only_checks():
    called = []

    def fetch(path, context):
        called.append(path)
        return response(path, context)

    report = verify(None, fetch=fetch)
    assert report["status"] == "verified"
    assert called == list(EXPECTED)
    assert report["gate_decision"] == "not_evaluated"


def test_private_boundary_rejects_redirect_health_mismatch_and_exposure():
    def fetch(path, context):
        status, headers, body = response(path, context)
        if path == "/ready":
            return status, headers, b'{"status":"not_ready"}'
        if path == "/login":
            return 302, headers, b""
        if path == "/metrics":
            return 200, headers, b"synthetic private content"
        if path == "/api/support":
            raise OSError("synthetic private diagnostic")
        return status, headers, body

    report = verify(None, fetch=fetch)
    assert report["status"] == "failed"
    assert len(report["issues"]) == 4
    assert "synthetic private" not in str(report)
