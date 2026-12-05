"""Minimal thread-safe Prometheus exposition without external dependencies."""
import threading
import time

_lock = threading.Lock()
_counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_started_at = time.time()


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
    lines = []
    typed: set[str] = set()
    for kind, series in (("counter", counters), ("gauge", gauges)):
        for (name, label_key), value in series:
            if name not in typed:
                typed.add(name)
                lines.append(f"# TYPE {name} {kind}")
            lines.append(f"{name}{_format_labels(label_key)} {value}")
    lines.append("# TYPE commerceops_process_uptime_seconds gauge")
    lines.append(f"commerceops_process_uptime_seconds {time.time() - _started_at:.3f}")
    return "\n".join(lines) + "\n"


def record_request(method: str, route: str, status: int, duration_ms: float) -> None:
    """Record one handled HTTP request for the /metrics endpoint."""
    inc_counter(
        "commerceops_http_requests_total",
        method=method,
        route=route,
        status=str(status),
    )
    observe_duration("commerceops_http_request_duration", duration_ms / 1000.0,
                     method=method)
