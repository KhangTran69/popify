"""Observability contract: metrics expose aggregates only, logging stays structured."""

import json
import logging

from fastapi.testclient import TestClient

from app import main
from app.db import get_db
from app.metrics import record_request, render, set_gauge


def override_no_db():
    raise AssertionError("metrics must not require a database session")


def test_metrics_expose_request_counters_without_database(tmp_path, monkeypatch):
    monkeypatch.setitem(main.app.dependency_overrides, get_db, override_no_db)
    client = TestClient(main.app, raise_server_exceptions=False)
    first = client.get("/metrics")
    assert first.status_code == 200
    client.get("/metrics")
    body = client.get("/metrics").text
    assert body.count('commerceops_http_requests_total{method="GET",route="/metrics"') >= 1
    # Never expose correlation IDs or raw paths in the exposition.
    assert "correlation" not in body and "/nope" not in body
    assert "# TYPE commerceops_http_requests_total counter" in body
    assert "# TYPE commerceops_process_uptime_seconds gauge" in body
    assert "popify_database_metrics_available 0" in body
    assert "popify_queue_due_items" not in body
    assert body.endswith("\n")


def test_metrics_render_includes_gauges_and_stable_labels():
    set_gauge("commerceops_test_gauge", 3.5, bucket="synthetic")
    body = render()
    assert 'commerceops_test_gauge{bucket="synthetic"} 3.5' in body
    assert "# TYPE commerceops_test_gauge gauge" in body


def test_production_logging_renders_single_json_line():
    formatter = main.JsonLogFormatter()
    record = logging.LogRecord("commerceops", logging.WARNING, __file__, 1, "boom", None, None)
    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "WARNING" and parsed["message"] == "boom"
    assert parsed["logger"] == "commerceops" and "timestamp" in parsed


def test_queue_wait_histogram_is_cumulative(monkeypatch):
    from app import metrics
    from app.metrics import record_queue_wait, render

    monkeypatch.setattr(metrics, "_queue_wait_buckets", {})
    monkeypatch.setattr(metrics, "_queue_wait_sums", {})
    monkeypatch.setattr(metrics, "_queue_wait_counts", dict.fromkeys(("orders", "support"), 0))
    assert 'commerceops_queue_wait_seconds_count{kind="orders"} 0' in render()
    assert 'commerceops_queue_wait_seconds_bucket{kind="support",le="120"} 0' in render()
    record_queue_wait("orders", 0.5)
    record_queue_wait("orders", 200)
    body = render()
    assert "# TYPE commerceops_queue_wait_seconds histogram" in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="orders",le="1"} 1' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="orders",le="120"} 1' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="orders",le="300"} 2' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="orders",le="+Inf"} 2' in body
    assert 'commerceops_queue_wait_seconds_sum{kind="orders"} 200.5' in body
    assert 'commerceops_queue_wait_seconds_count{kind="orders"} 2' in body


def test_invalid_queue_wait_is_not_counted_as_instant_success():
    from app.metrics import record_queue_wait, render

    def invalid_count():
        prefix = 'popify_invalid_queue_wait_samples_total{kind="other"} '
        return int(
            next(
                line.removeprefix(prefix)
                for line in render().splitlines()
                if line.startswith(prefix)
            )
        )

    before = invalid_count()
    for invalid in (-5, float("nan"), float("inf"), float("-inf")):
        record_queue_wait("clock-skew-test", invalid)
    body = render()
    record_queue_wait("clock-skew-test", 1)
    assert invalid_count() == before + 5
    assert 'kind="clock-skew-test"' not in body


def test_process_uptime_uses_monotonic_clock(monkeypatch):
    from app import metrics

    monkeypatch.setattr(metrics.time, "monotonic", lambda: metrics._started_at + 7)
    monkeypatch.setattr(metrics.time, "time", lambda: -1000)
    assert "commerceops_process_uptime_seconds 7.000" in render()


def test_http_method_labels_are_bounded_and_do_not_leak_request_tokens():
    client = TestClient(main.app, raise_server_exceptions=False)
    for method in ("SYNTHETIC-UNRECOGNIZED-ONE", "SYNTHETIC-UNRECOGNIZED-TWO"):
        assert client.request(method, "/live").status_code == 405
    body = client.get("/metrics").text
    assert 'method="OTHER"' in body
    assert "SYNTHETIC-UNRECOGNIZED" not in body


def test_request_duration_samples_retain_the_bounded_route_label():
    duration_prefix = (
        "commerceops_http_request_duration_seconds_count"
        '{method="POST",route="/api/n8n/process-next"} '
    )
    request_prefix = (
        'commerceops_http_requests_total{method="POST",route="/api/n8n/process-next",status="200"} '
    )

    def sample_value(body, prefix):
        line = next(
            (line for line in body.splitlines() if line.startswith(prefix)),
            None,
        )
        if line is None:
            return 0.0
        return float(line.removeprefix(prefix))

    before = render()
    record_request("POST", "/api/n8n/process-next", 200, 12)
    after = render()
    assert sample_value(after, duration_prefix) == (sample_value(before, duration_prefix) + 1)
    assert sample_value(after, request_prefix) == sample_value(before, request_prefix) + 1


def test_webhook_histogram_separates_the_500_millisecond_boundary():
    def bucket(limit):
        prefix = f'popify_shopify_webhook_acknowledgment_seconds_bucket{{le="{limit}"}} '
        line = next(line for line in render().splitlines() if line.startswith(prefix))
        return int(line.removeprefix(prefix))

    on_time, one_second = bucket("0.5"), bucket("1")
    record_request("POST", "/webhooks/shopify/orders", 202, 500)
    record_request("POST", "/webhooks/shopify/orders", 202, 500.01)
    record_request("POST", "/api/support", 202, 1)
    assert bucket("0.5") == on_time + 1
    assert bucket("1") == one_second + 2


def test_invalid_webhook_timing_does_not_poison_latency_histogram():
    def sample(name):
        return float(
            next(line.rsplit(" ", 1)[1] for line in render().splitlines() if line.startswith(name))
        )

    count = "popify_shopify_webhook_acknowledgment_seconds_count "
    total = "popify_shopify_webhook_acknowledgment_seconds_sum "
    invalid = "popify_invalid_webhook_ack_samples_total "
    before = (sample(count), sample(total), sample(invalid))
    for value in (-1, float("nan"), float("inf")):
        record_request("POST", "/webhooks/shopify/orders", 202, value)
    assert (sample(count), sample(total), sample(invalid)) == (
        before[0],
        before[1],
        before[2] + 3,
    )


def test_intake_phase_diagnostics_refuse_missing_or_invalid_chronology():
    from app.intake_timing import STAGES, phase_durations

    marks = {stage: float(index + 1) for index, (stage, _) in enumerate(STAGES)}
    end = float(len(STAGES) + 1)
    assert sum(phase_durations(0.0, end, marks).values()) == end * 1000
    for invalid in (
        None,
        {},
        {**marks, "flushed": float("nan")},
        {**marks, "committed": end + 1},
    ):
        assert phase_durations(0.0, end, invalid) is None
