"""Measure concurrent signed intake and competing order-worker capacity."""

import argparse
import base64
import hashlib
import hmac
import json
import math
import os
import platform
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal, engine
from app.models import Delivery, Order
from scripts.benchmark import percentile_ms

MAX_ACK_P95_MS = 500
MAX_QUEUE_P95_MS = 120_000


def latency_summary(samples: list[float]) -> dict:
    if not samples:
        return {
            "count": 0,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "mean_ms": None,
            "max_ms": None,
        }
    return {
        "count": len(samples),
        "p50_ms": percentile_ms(samples, 0.50),
        "p95_ms": percentile_ms(samples, 0.95),
        "p99_ms": percentile_ms(samples, 0.99),
        "mean_ms": round(sum(samples) / len(samples), 3),
        "max_ms": round(max(samples), 3),
    }


def status_summary(values) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        key = str(value)
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (len(item[0]), item[0])))


def load_failures(report: dict, *, max_drain_seconds: float = 120) -> list[str]:
    failures = []
    for index, result in enumerate(report["rounds"], start=1):
        prefix = f"round {index}:"
        expected = result["configured_events"]
        if result["processed"] != expected:
            failures.append(f"{prefix} processed {result['processed']}/{expected} deliveries")
        queue_count = result["queue_wait"]["count"]
        if queue_count != result["processed"]:
            failures.append(
                f"{prefix} queue-wait samples {queue_count}/{result['processed']} processed deliveries"
            )
        unexpected_intake = {
            status: count for status, count in result["intake_statuses"].items() if status != "202"
        }
        if unexpected_intake:
            failures.append(f"{prefix} unexpected intake statuses {unexpected_intake}")
        unexpected_worker = {
            status: count
            for status, count in result["worker_statuses"].items()
            if status not in {"processed", "idle"}
        }
        if unexpected_worker:
            failures.append(f"{prefix} unexpected worker statuses {unexpected_worker}")
        intake_p95 = result["intake_latency"]["p95_ms"]
        if intake_p95 is None:
            failures.append(f"{prefix} intake p95 unavailable")
        elif intake_p95 > MAX_ACK_P95_MS:
            failures.append(
                f"{prefix} intake p95 {float(intake_p95):.1f} ms exceeds {MAX_ACK_P95_MS} ms"
            )
        queue_p95 = result["queue_wait"]["p95_ms"]
        if queue_p95 is None:
            failures.append(f"{prefix} queue p95 unavailable")
        elif queue_p95 > MAX_QUEUE_P95_MS:
            failures.append(
                f"{prefix} queue p95 {float(queue_p95):.1f} ms exceeds {MAX_QUEUE_P95_MS} ms"
            )
        if result["drain_seconds"] > max_drain_seconds:
            failures.append(
                f"{prefix} drain {result['drain_seconds']:.3f}s exceeds {max_drain_seconds:.3f}s"
            )
    return failures


def _chunks(items: list, count: int):
    size = max(1, math.ceil(len(items) / count))
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _loopback_base_url(value: str) -> str:
    parsed = urlsplit(value.rstrip("/"))
    if (
        parsed.scheme not in ("http", "https")
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("--base-url must be a loopback HTTP(S) origin")
    return value.rstrip("/")


def _signed_order(key: str) -> tuple[bytes, dict[str, str]]:
    # Stable bytes make the deliberate replay an exact duplicate.
    source_at = "2026-12-08T00:00:00+00:00"
    payload = {
        "id": key,
        "name": "#" + key,
        "email": "load@example.test",
        "currency": "USD",
        "total_price": "1.00",
        "financial_status": "paid",
        "fulfillment_status": None,
        "created_at": source_at,
        "updated_at": source_at,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = base64.b64encode(
        hmac.new(settings.shopify_webhook_secret.encode(), raw, hashlib.sha256).digest()
    ).decode()
    return raw, {
        "X-Shopify-Hmac-SHA256": signature,
        "X-Shopify-Webhook-Id": key,
        "X-Shopify-Event-Id": key,
        "X-Shopify-Topic": "orders/create",
        "X-Shopify-Shop-Domain": "loadtest.myshopify.com",
    }


def _replay_matches(
    status_code: int,
    body: dict,
    expected_delivery_id: int | None,
) -> bool:
    delivery_id = body.get("delivery_id")
    return (
        status_code == 200
        and body.get("duplicate") is True
        and type(expected_delivery_id) is int
        and type(delivery_id) is int
        and delivery_id == expected_delivery_id
    )


def _post_order(
    client: httpx.Client,
    key: str,
    *,
    replay=False,
    expected_delivery_id: int | None = None,
) -> dict:
    raw, headers = _signed_order(key)
    started = time.perf_counter()
    try:
        response = client.post("/webhooks/shopify/orders", content=raw, headers=headers)
        elapsed_ms = (time.perf_counter() - started) * 1000
        body = response.json()
        if replay:
            valid = _replay_matches(response.status_code, body, expected_delivery_id)
        else:
            valid = response.status_code == 202 and type(body.get("delivery_id")) is int
        return {
            "key": key,
            "status": response.status_code,
            "latency_ms": elapsed_ms,
            "valid": valid,
            "delivery_id": body.get("delivery_id"),
        }
    except Exception as exc:  # noqa: BLE001 - command artifact records only the type
        return {
            "key": key,
            "status": "exception:" + type(exc).__name__,
            "latency_ms": (time.perf_counter() - started) * 1000,
            "valid": False,
            "delivery_id": None,
        }


def _produce(
    base_url: str,
    keys: list[str],
    producer_count: int,
    *,
    replay=False,
    expected_delivery_ids: dict[str, int] | None = None,
) -> list[dict]:
    def run(chunk):
        with httpx.Client(base_url=base_url, timeout=20, trust_env=False) as client:
            return [
                _post_order(
                    client,
                    key,
                    replay=replay,
                    expected_delivery_id=(expected_delivery_ids or {}).get(key),
                )
                for key in chunk
            ]

    results = []
    with ThreadPoolExecutor(max_workers=producer_count) as pool:
        futures = [pool.submit(run, chunk) for chunk in _chunks(keys, producer_count)]
        for future in as_completed(futures):
            results.extend(future.result())
    assert len(results) == len(keys)
    return results


def _drain_existing(base_url: str, worker_secret: str) -> int:
    calls = 0
    with httpx.Client(base_url=base_url, timeout=20, trust_env=False) as client:
        for _ in range(1_000):
            response = client.post(
                "/api/n8n/process-next",
                params={"batch_size": 5},
                headers={"X-N8N-Secret": worker_secret},
            )
            response.raise_for_status()
            if response.json().get("status") == "idle":
                return calls
            calls += 1
    raise RuntimeError("Existing delivery backlog did not drain within 1,000 worker calls")


def _process_round(
    base_url: str,
    worker_secret: str,
    event_count: int,
    worker_count: int,
    *,
    drain_deadline_seconds: float,
) -> tuple[int, dict[str, int], list[float], float]:
    lock = threading.Lock()
    done = threading.Event()
    statuses: list[str] = []
    latencies: list[float] = []
    terminal = 0
    started = time.perf_counter()

    def worker():
        nonlocal terminal
        with httpx.Client(base_url=base_url, timeout=20, trust_env=False) as client:
            while not done.is_set() and time.perf_counter() - started < drain_deadline_seconds:
                request_started = time.perf_counter()
                try:
                    response = client.post(
                        "/api/n8n/process-next",
                        params={"batch_size": 1},
                        headers={"X-N8N-Secret": worker_secret},
                    )
                    response.raise_for_status()
                    state = str(response.json().get("status", "unknown"))
                except Exception as exc:  # noqa: BLE001 - aggregate failure type only
                    state = "exception:" + type(exc).__name__
                elapsed_ms = (time.perf_counter() - request_started) * 1000
                with lock:
                    statuses.append(state)
                    latencies.append(elapsed_ms)
                    if state in {"processed", "failed", "exhausted", "ambiguous"}:
                        terminal += 1
                    if terminal >= event_count:
                        done.set()
                if state == "idle":
                    time.sleep(0.01)

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = [pool.submit(worker) for _ in range(worker_count)]
        for future in futures:
            future.result()
    drain_seconds = time.perf_counter() - started
    return terminal, status_summary(statuses), latencies, drain_seconds


def _persisted_results(keys: list[str], *, expected_processed: int) -> tuple[int, list[float]]:
    with SessionLocal() as db:
        deliveries = list(db.scalars(select(Delivery).where(Delivery.webhook_id.in_(keys))).all())
        orders = list(db.scalars(select(Order).where(Order.external_id.in_(keys))).all())
        waits = [
            max(0.0, (item.processed_at - item.received_at).total_seconds() * 1000)
            for item in deliveries
            if item.status == "processed" and item.processed_at is not None
        ]
        processed = sum(item.status == "processed" for item in deliveries)
        if len(deliveries) != len(keys):
            raise RuntimeError(
                f"Persisted {len(deliveries)}/{len(keys)} expected intake deliveries"
            )
        if processed != expected_processed:
            raise RuntimeError(
                f"Processed {processed}/{expected_processed} expected intake deliveries"
            )
        if len(waits) != processed:
            raise RuntimeError(
                f"Recorded {len(waits)}/{processed} processed-delivery wait timestamps"
            )
        if len(orders) != processed:
            raise RuntimeError(f"Persisted {len(orders)}/{processed} expected orders")
        return processed, waits


def _run_round(
    base_url: str,
    worker_secret: str,
    run_id: str,
    level_index: int,
    *,
    event_count: int,
    producer_count: int,
    worker_count: int,
    replay_count: int,
    drain_deadline_seconds: float,
) -> dict:
    prefix = f"load-{run_id}-{level_index}"
    keys = [f"{prefix}-{index}" for index in range(event_count)]
    _drain_existing(base_url, worker_secret)

    intake = _produce(base_url, keys, producer_count)
    invalid = [item for item in intake if not item["valid"]]
    if invalid:
        raise RuntimeError(
            f"Concurrent intake failed for {len(invalid)} requests; first status "
            f"{invalid[0]['status']}"
        )

    replay_keys = keys[:: max(1, len(keys) // max(1, replay_count))][:replay_count]
    expected_delivery_ids = {
        item["key"]: item["delivery_id"] for item in intake if type(item["delivery_id"]) is int
    }
    replays = _produce(
        base_url,
        replay_keys,
        producer_count,
        replay=True,
        expected_delivery_ids=expected_delivery_ids,
    )
    if any(not item["valid"] for item in replays):
        raise RuntimeError("A concurrent webhook replay did not return the same durable delivery")

    terminal, worker_statuses, worker_latencies, drain_seconds = _process_round(
        base_url,
        worker_secret,
        event_count,
        worker_count,
        drain_deadline_seconds=drain_deadline_seconds,
    )
    processed, waits = _persisted_results(keys, expected_processed=event_count)
    return {
        "worker_concurrency": worker_count,
        "configured_events": event_count,
        "processed": processed,
        "terminal_worker_outcomes": terminal,
        "intake_statuses": status_summary([item["status"] for item in intake]),
        "replay_count": len(replays),
        "replay_statuses": status_summary([item["status"] for item in replays]),
        "worker_statuses": worker_statuses,
        "intake_latency": latency_summary([item["latency_ms"] for item in intake]),
        "replay_latency": latency_summary([item["latency_ms"] for item in replays]),
        "worker_call_latency": latency_summary(worker_latencies),
        "queue_wait": latency_summary(waits),
        "drain_seconds": round(drain_seconds, 3),
        "throughput_items_per_second": round(processed / drain_seconds, 3)
        if drain_seconds
        else None,
    }


def _commit() -> str:
    configured = os.environ.get("POPIFY_LOAD_TEST_COMMIT")
    import subprocess

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return configured or "unavailable"
    if result.returncode:
        return configured or "unavailable"
    commit = configured or result.stdout.strip()
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
    )
    if changed.returncode == 0 and changed.stdout.strip():
        commit += " + working tree changes"
    return commit


def run(
    *,
    base_url: str,
    event_count: int,
    producer_count: int,
    worker_levels: list[int],
    replay_count: int,
    drain_deadline_seconds: float,
) -> dict:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Concurrent load verification requires PostgreSQL")
    if (
        os.environ.get("POPIFY_ENV") != "development"
        or settings.llm_mode != "mock"
        or settings.shopify_admin_token
        or settings.openai_api_key
        or settings.n8n_dispatch_enabled
        or not settings.shopify_webhook_secret
        or not settings.n8n_webhook_secret
    ):
        raise RuntimeError("Concurrent load verification requires the isolated mock configuration")
    base_url = _loopback_base_url(base_url)
    run_id = uuid.uuid4().hex[:12]
    rounds = [
        _run_round(
            base_url,
            settings.n8n_webhook_secret,
            run_id,
            index,
            event_count=event_count,
            producer_count=producer_count,
            worker_count=workers,
            replay_count=min(replay_count, event_count),
            drain_deadline_seconds=drain_deadline_seconds,
        )
        for index, workers in enumerate(worker_levels)
    ]
    return {
        "load_test": "concurrent signed intake with competing order workers",
        "run_id": run_id,
        "commit": _commit(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "database": engine.dialect.name,
        "database_scope": "configured disposable PostgreSQL database",
        "producer_concurrency": producer_count,
        "rounds": rounds,
        "thresholds": {
            "intake_p95_ms": MAX_ACK_P95_MS,
            "queue_p95_ms": MAX_QUEUE_P95_MS,
            "drain_seconds": drain_deadline_seconds,
        },
        "measurement_scope": (
            "Loopback HTTP against one API process and disposable PostgreSQL, with fixed "
            "signed intake concurrency and a worker-concurrency curve. n8n is intentionally "
            "not invoked; no provider, customer message, refund, or cancellation is used."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable", action="store_true")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--count", type=int, default=80, help="New deliveries per worker level (1–500)"
    )
    parser.add_argument("--producers", type=int, default=8, help="Concurrent intake clients (1–16)")
    parser.add_argument(
        "--worker-levels",
        default="1,2,4,8",
        help="Comma-separated concurrent worker counts (1–16 each)",
    )
    parser.add_argument("--replays", type=int, default=10, help="Ignored webhook replays per level")
    parser.add_argument("--drain-seconds", type=float, default=120)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if not args.confirm_disposable:
        parser.error(
            "--confirm-disposable is required; this command appends synthetic PostgreSQL rows"
        )
    if not 1 <= args.count <= 500:
        parser.error("--count must be between 1 and 500")
    if not 1 <= args.producers <= 16:
        parser.error("--producers must be between 1 and 16")
    if not 0 <= args.replays <= 500:
        parser.error("--replays must be between 0 and 500")
    if not 1 <= args.drain_seconds <= 600:
        parser.error("--drain-seconds must be between 1 and 600")
    try:
        worker_levels = sorted({int(value) for value in args.worker_levels.split(",")})
    except ValueError:
        parser.error("--worker-levels must be comma-separated integers")
    if not worker_levels or worker_levels[0] < 1 or worker_levels[-1] > 16:
        parser.error("--worker-levels must contain integers between 1 and 16")

    try:
        report = run(
            base_url=args.base_url,
            event_count=args.count,
            producer_count=args.producers,
            worker_levels=worker_levels,
            replay_count=args.replays,
            drain_deadline_seconds=args.drain_seconds,
        )
    except Exception as exc:  # noqa: BLE001 - command boundary reports a nonzero status
        print(f"LOAD TEST UNAVAILABLE: {type(exc).__name__}: {exc}")
        return 2
    failures = load_failures(report, max_drain_seconds=args.drain_seconds)
    report["failures"] = failures
    text = json.dumps(report, indent=2)
    if args.report:
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
