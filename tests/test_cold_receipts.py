from app.privacy import minimized_order_payload
from app.services.intake import normalize_order
from scripts.verify_cold_receipts import ROUNDS, cold_payload, summarize


def samples():
    return [
        {
            "round": index,
            "network_ms": 20.0,
            "verified": True,
            "server": {"receipt_count": 1, "invalid_count": 0},
        }
        for index in range(1, ROUNDS + 1)
    ]


def test_first_slow_receipt_is_never_excluded():
    observations = samples()
    assert summarize(observations)["passed"]
    observations[0]["network_ms"] = 4531.949
    report = summarize(observations)
    assert report["complete"] and not report["passed"]
    assert report["network_ack_p95_ms"] == 4531.949


def test_incomplete_or_unverified_receipts_fail_even_with_fast_latency():
    for field, value in (
        ("verified", False),
        ("round", 2),
        ("network_ms", None),
        ("server", {"receipt_count": 2, "invalid_count": 0}),
        ("server", {"receipt_count": 1, "invalid_count": 1}),
    ):
        observations = samples()
        observations[0][field] = value
        assert not summarize(observations)["passed"]
    assert not summarize(samples()[:-1])["passed"]


def test_cold_payload_is_processable_and_minimizes_unneeded_fields():
    payload = cold_payload("synthetic-cold")
    minimized = minimized_order_payload(payload)
    assert "shipping_address" not in minimized and "line_items" not in minimized
    order = normalize_order(minimized)
    assert order["external_id"] == "synthetic-cold"
    assert order["source_updated_at"].year == 2026
    assert order["total"] == "12.00" and order["email"] == "synthetic@example.test"
