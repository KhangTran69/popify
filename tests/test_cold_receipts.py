from app.privacy import minimized_order_payload
from app.services.intake import normalize_order
from scripts.collect_webhook_timing import LABELS
from scripts.verify_cold_receipts import ROUNDS, cold_payload, postgres_slow_statements, summarize


def samples():
    observations = []
    for index in range(1, ROUNDS + 1):
        first = {
            "ordinal": 1,
            "duration_ms": len(LABELS),
            "phases_ms": dict.fromkeys(LABELS, 1.0),
        }
        observations.append(
            {
                "round": index,
                "network_ms": 20.0,
                "verified": True,
                "client_phases_ms": {
                    "connect_and_send": 2.0,
                    "wait_for_headers": 17.0,
                    "read_body": 1.0,
                },
                "server": {
                    "receipt_count": 1,
                    "invalid_count": 0,
                    "first": first,
                    "slowest": first,
                },
            }
        )
    return observations


def test_first_slow_receipt_is_never_excluded():
    observations = samples()
    assert summarize(observations)["passed"]
    observations[0]["network_ms"] = 4531.949
    observations[0]["client_phases_ms"]["wait_for_headers"] = 4528.949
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


def test_cold_summary_retains_slowest_phase_even_when_other_round_is_slowest():
    observations = samples()
    observations[0]["network_ms"] = 100
    observations[0]["client_phases_ms"]["wait_for_headers"] = 97
    first = observations[1]["server"]["first"]
    first["phases_ms"]["database_commit"] = 42.0
    first["duration_ms"] += 41
    observations[1]["network_ms"] = 60
    observations[1]["client_phases_ms"]["wait_for_headers"] = 57
    report = summarize(observations)
    assert report["passed"]
    assert report["network_ack_p95_ms"] == 100
    assert report["phase_maxima"]["database_commit"] == {"round": 2, "duration_ms": 42.0}


def test_cold_diagnostics_reject_incomplete_phases_and_preserve_latency_difference():
    observations = samples()
    report = summarize(observations)
    assert report["passed"]
    assert report["client_phase_maxima"]["wait_for_headers"]["duration_ms"] == 17
    assert report["client_server_differences"][0]["client_minus_server_ms"] == 20 - len(LABELS)
    observations[0]["client_phases_ms"]["read_body"] = 10
    assert not summarize(observations)["passed"]
    observations = samples()
    observations[0]["server"]["first"]["phases_ms"].pop(LABELS[0])
    assert not summarize(observations)["passed"]


def test_postgres_slow_statement_observations_never_export_sql_or_parameters():
    report = postgres_slow_statements(
        [
            "LOG: duration: 685.031 ms  statement: COMMIT",
            "LOG: duration: 123.000 ms  execute <unnamed>: INSERT INTO audit_events (details)",
            "DETAIL: parameters: private-synthetic-marker",
            "LOG: duration: 200.000 ms  statement: SELECT private-synthetic-marker",
        ]
    )
    assert report == {
        "commit": {"count": 1, "max_ms": 685.031},
        "audit_insert": {"count": 1, "max_ms": 123.0},
        "other": {"count": 1, "max_ms": 200.0},
    }
    assert "private-synthetic-marker" not in str(report)
