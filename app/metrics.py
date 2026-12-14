"""Minimal thread-safe Prometheus exposition without external dependencies."""

import math
import threading
import time

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
QUEUE_WAIT_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600)
_queue_wait_buckets: dict[tuple[str, float], int] = {}
_queue_wait_sums: dict[str, float] = {}
_queue_wait_counts: dict[str, int] = dict.fromkeys(("orders", "support"), 0)
_invalid_queue_waits = dict.fromkeys(("orders", "support", "other"), 0)
_admission_active = dict.fromkeys(("ordinary", "orders", "support", "approvals"), 0)
_admission_rejections = dict.fromkeys(
    (
        (kind, reason)
        for kind in ("login", "orders", "support", "worker", "other")
        for reason in (
            "login_capacity",
            "mutation_capacity",
            "invalid_length",
            "body_size",
            "body_timeout",
        )
    ),
    0,
)
WEBHOOK_ACK_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
_webhook_ack_buckets = dict.fromkeys(WEBHOOK_ACK_BUCKETS, 0)
_webhook_ack_sum = 0.0
_webhook_ack_count = 0
_invalid_webhook_ack_count = 0
_started_at = time.monotonic()
_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
)


def normalized_method(method: str) -> str:
    """Do not create metric series or log fields from arbitrary request tokens."""
    return method if method in _HTTP_METHODS else "OTHER"


def inc_counter(name: str, value: float = 1.0, **labels: str) -> None:
    label_key = tuple(sorted(labels.items()))
    with _lock:
        key = (name, label_key)
        _counters[key] = _counters.get(key, 0.0) + value


def set_gauge(name: str, value: float, **labels: str) -> None:
    label_key = tuple(sorted(labels.items()))
    with _lock:
        _gauges[(name, label_key)] = value


def observe_duration(name: str, seconds: float, **labels: str) -> None:
    """Track a summed duration plus its sample count (Prometheus summary style)."""
    inc_counter(name + "_seconds_total", seconds, **labels)
    inc_counter(name + "_seconds_count", 1.0, **labels)


def record_admission_active(kind: str, change: int) -> None:
    with _lock:
        _admission_active[kind] += change


def record_admission_rejection(kind: str, reason: str) -> None:
    """Fixed labels only; admission failure never contributes an acknowledgment sample."""
    with _lock:
        if (kind, reason) in _admission_rejections:
            _admission_rejections[(kind, reason)] += 1


def record_queue_wait(kind: str, seconds: float) -> None:
    """Record one queue wait observation (first attempts only) for the histogram."""
    with _lock:
        if kind not in ("orders", "support") or not math.isfinite(seconds) or seconds < 0:
            label = kind if kind in ("orders", "support") else "other"
            _invalid_queue_waits[label] += 1
            return
        for bound in QUEUE_WAIT_BUCKETS:
            if seconds <= bound:
                key = (kind, bound)
                _queue_wait_buckets[key] = _queue_wait_buckets.get(key, 0) + 1
        _queue_wait_sums[kind] = _queue_wait_sums.get(kind, 0.0) + seconds
        _queue_wait_counts[kind] = _queue_wait_counts.get(kind, 0) + 1


def _record_webhook_acknowledgment(seconds: float) -> None:
    global _invalid_webhook_ack_count, _webhook_ack_count, _webhook_ack_sum
    with _lock:
        if not math.isfinite(seconds) or seconds < 0:
            _invalid_webhook_ack_count += 1
            return
        for bound in WEBHOOK_ACK_BUCKETS:
            if seconds <= bound:
                _webhook_ack_buckets[bound] += 1
        _webhook_ack_count += 1
        _webhook_ack_sum += seconds


def _format_labels(label_key: tuple[tuple[str, str], ...]) -> str:
    if not label_key:
        return ""
    inner = ",".join(f'{name}="{value}"' for name, value in label_key)
    return "{" + inner + "}"


def render() -> str:
    """Render the metrics registry in Prometheus text format 0.0.4."""
    with _lock:
        counters = sorted(_counters.items())
        gauges = sorted(_gauges.items())
        queue_wait_buckets = dict(_queue_wait_buckets)
        queue_wait_sums = dict(_queue_wait_sums)
        queue_wait_counts = dict(_queue_wait_counts)
        invalid_queue_waits = dict(_invalid_queue_waits)
        admission_rejections = dict(_admission_rejections)
        admission_active = dict(_admission_active)
        webhook_ack_buckets = dict(_webhook_ack_buckets)
        webhook_ack_count = _webhook_ack_count
        webhook_ack_sum = _webhook_ack_sum
        invalid_webhook_ack_count = _invalid_webhook_ack_count
    lines = []
    typed: set[str] = set()
    for kind, series in (("counter", counters), ("gauge", gauges)):
        for (name, label_key), value in series:
            if name not in typed:
                typed.add(name)
                lines.append(f"# TYPE {name} {kind}")
            lines.append(f"{name}{_format_labels(label_key)} {value}")
    if queue_wait_counts:
        lines.append("# TYPE commerceops_queue_wait_seconds histogram")
        for kind in sorted(queue_wait_counts):
            for bound in QUEUE_WAIT_BUCKETS:
                bucket_count = queue_wait_buckets.get((kind, bound), 0)
                lines.append(
                    "commerceops_queue_wait_seconds_bucket"
                    f'{{kind="{kind}",le="{bound:g}"}} {bucket_count:g}'
                )
            count = queue_wait_counts[kind]
            lines.append(
                f'commerceops_queue_wait_seconds_bucket{{kind="{kind}",le="+Inf"}} {count:g}'
            )
            lines.append(
                f'commerceops_queue_wait_seconds_sum{{kind="{kind}"}} '
                f"{queue_wait_sums.get(kind, 0.0):g}"
            )
            lines.append(f'commerceops_queue_wait_seconds_count{{kind="{kind}"}} {count:g}')
    lines.append("# TYPE popify_invalid_queue_wait_samples_total counter")
    for kind, count in sorted(invalid_queue_waits.items()):
        lines.append(f'popify_invalid_queue_wait_samples_total{{kind="{kind}"}} {count}')
    lines.append("# TYPE popify_mutation_admission_active gauge")
    for kind, active in sorted(admission_active.items()):
        lines.append(f'popify_mutation_admission_active{{kind="{kind}"}} {active}')
    lines.append("# TYPE popify_admission_rejections_total counter")
    for (kind, reason), count in sorted(admission_rejections.items()):
        lines.append(
            f'popify_admission_rejections_total{{kind="{kind}",reason="{reason}"}} {count}'
        )
    lines.append("# TYPE popify_invalid_webhook_ack_samples_total counter")
    lines.append(f"popify_invalid_webhook_ack_samples_total {invalid_webhook_ack_count}")
    ack_metric = "popify_shopify_webhook_acknowledgment_seconds"
    lines.append(f"# TYPE {ack_metric} histogram")
    for upper_bound, cumulative_count in webhook_ack_buckets.items():
        lines.append(f'{ack_metric}_bucket{{le="{upper_bound:g}"}} {cumulative_count}')
    lines.append(f'{ack_metric}_bucket{{le="+Inf"}} {webhook_ack_count}')
    lines.append(f"{ack_metric}_sum {webhook_ack_sum:.9f}")
    lines.append(f"{ack_metric}_count {webhook_ack_count}")
    lines.append("# TYPE commerceops_process_uptime_seconds gauge")
    lines.append(f"commerceops_process_uptime_seconds {time.monotonic() - _started_at:.3f}")
    return "\n".join(lines) + "\n"


def record_request(method: str, route: str, status: int, duration_ms: float) -> None:
    """Record one handled HTTP request for the /metrics endpoint."""
    method = normalized_method(method)
    inc_counter(
        "commerceops_http_requests_total",
        method=method,
        route=route,
        status=str(status),
    )
    if math.isfinite(duration_ms) and duration_ms >= 0:
        observe_duration(
            "commerceops_http_request_duration",
            duration_ms / 1000.0,
            method=method,
            route=route,
        )
    if method == "POST" and route == "/webhooks/shopify/orders" and status == 202:
        # This route returns 202 only after a new signed delivery is committed.
        _record_webhook_acknowledgment(duration_ms / 1000.0)
