"""Minimal thread-safe Prometheus exposition without external dependencies."""

import threading
import time

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
QUEUE_WAIT_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600)
_queue_wait_buckets: dict[tuple[str, float], int] = {}
_queue_wait_sums: dict[str, float] = {}
_queue_wait_counts: dict[str, int] = {}
_started_at = time.time()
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
    inc_counter(name + "_count", 1.0, **labels)


def record_queue_wait(kind: str, seconds: float) -> None:
    """Record one queue wait observation (first attempts only) for the histogram."""
    seconds = max(0.0, seconds)
    with _lock:
        for bound in QUEUE_WAIT_BUCKETS:
            if seconds <= bound:
                key = (kind, bound)
                _queue_wait_buckets[key] = _queue_wait_buckets.get(key, 0) + 1
        _queue_wait_sums[kind] = _queue_wait_sums.get(kind, 0.0) + seconds
        _queue_wait_counts[kind] = _queue_wait_counts.get(kind, 0) + 1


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
    lines.append("# TYPE commerceops_process_uptime_seconds gauge")
    lines.append(f"commerceops_process_uptime_seconds {time.time() - _started_at:.3f}")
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
    observe_duration("commerceops_http_request_duration", duration_ms / 1000.0, method=method)
