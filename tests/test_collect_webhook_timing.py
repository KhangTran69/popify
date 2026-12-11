import json

from scripts.collect_webhook_timing import LABELS, collect


def receipt(duration, phases):
    return {
        "event": "http_request",
        "method": "POST",
        "route": "/webhooks/shopify/orders",
        "status": 202,
        "duration_ms": duration,
        "webhook_phases_ms": phases,
        "correlation_id": "private-id",
        "payload": "private-payload",
    }


def test_retains_first_and_slowest_without_private_fields():
    phases = dict.fromkeys(LABELS, 1.0)
    slow = {**phases, "audit_and_commit": 4200.0}
    wrapped = {
        "event": "log_record",
        "logger": "commerceops",
        "message": json.dumps(receipt(4206, slow)),
    }
    report = collect(["unrelated log", json.dumps(receipt(7, phases)), json.dumps(wrapped)])
    assert report["receipt_count"] == 2
    assert report["invalid_count"] == 0
    assert report["first"]["duration_ms"] == 7
    assert report["slowest"]["phases_ms"]["audit_and_commit"] == 4200
    assert report["slowest"]["ordinal"] == 2
    assert "private-" not in json.dumps(report)


def test_missing_or_invalid_phases_are_not_fabricated():
    phases = dict.fromkeys(LABELS, 1.0)
    records = [
        receipt(5000, None),
        receipt(8, {**phases, "private": 1}),
        receipt(7, {**phases, LABELS[0]: float("nan")}),
        receipt(7, phases),
    ]
    report = collect(map(json.dumps, records))
    assert report["receipt_count"] == 4
    assert report["invalid_count"] == 3
    assert report["first"]["phases_ms"] is None
    assert report["slowest"]["duration_ms"] == 5000
    assert report["slowest"]["phases_ms"] is None
    assert collect([])["status"] == "no_observations"
