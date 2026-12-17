"""Repeat first signed receipts after fresh API processes in a disposable CI stack."""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

from scripts.benchmark import percentile_ms
from scripts.collect_webhook_timing import LABELS, collect, number

PROJECT = "popify-cold-start-ci"
SIGNING_KEY = "synthetic-ci-scheduled-intake-only"
ROUNDS = 6
LIMIT_MS = 500
CLIENT_PHASES = ("connect_and_send", "wait_for_headers", "read_body")


def compose(*args, combine_logs=False):
    return subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            PROJECT,
            "-f",
            "docker-compose.yml",
            "-f",
            "deploy/cold-receipts.compose.yml",
            *args,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combine_logs else subprocess.PIPE,
        text=True,
        timeout=300,
        check=True,
    ).stdout


def postgres_slow_statements(lines):
    """Reduce disposable database timing logs to fixed categories, never SQL text."""
    result = {key: {"count": 0, "max_ms": None} for key in ("commit", "audit_insert", "other")}
    for line in lines:
        match = re.search(
            r"duration: ([0-9]+(?:\.[0-9]+)?) ms\s+(?:statement|execute [^:]*):\s*(.*)",
            line,
        )
        if not match:
            continue
        duration = float(match[1])
        if not number(duration):
            raise ValueError("Invalid database timing")
        statement = match[2].upper()
        kind = (
            "commit"
            if statement.strip().rstrip(";") == "COMMIT"
            else "audit_insert"
            if statement.startswith("INSERT INTO AUDIT_EVENTS")
            else "other"
        )
        entry = result[kind]
        entry["count"] += 1
        if entry["max_ms"] is None or duration > entry["max_ms"]:
            entry["max_ms"] = duration
    return result


def postgres_wal_observation():
    """Read cumulative cluster counters; do not reset or force a statistics flush."""
    query = (
        "SELECT json_build_object('wal_records', wal_records, 'wal_bytes', wal_bytes, "
        "'wal_write', wal_write, 'wal_sync', wal_sync, 'wal_write_time', wal_write_time, "
        "'wal_sync_time', wal_sync_time) FROM pg_stat_wal"
    )
    raw = compose(
        "exec",
        "-T",
        "db",
        "sh",
        "-c",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
        "postgres-wal-observation",
        query,
    )
    value = json.loads(raw)
    expected = {
        "wal_records",
        "wal_bytes",
        "wal_write",
        "wal_sync",
        "wal_write_time",
        "wal_sync_time",
    }
    if (
        not isinstance(value, dict)
        or set(value) != expected
        or not all(number(item) for item in value.values())
    ):
        raise ValueError("Invalid WAL observation")
    return value


def send(raw, headers):
    connection = http.client.HTTPConnection("127.0.0.1", 8001, timeout=10)
    started = time.monotonic()
    try:
        connection.request("POST", "/webhooks/shopify/orders", body=raw, headers=headers)
        sent = time.monotonic()
        response = connection.getresponse()
        headers_received = time.monotonic()
        body = response.read()
        finished = time.monotonic()
        elapsed = (finished - started) * 1000
        phases = {
            "connect_and_send": (sent - started) * 1000,
            "wait_for_headers": (headers_received - sent) * 1000,
            "read_body": (finished - headers_received) * 1000,
        }
        return response.status, json.loads(body), elapsed, phases
    finally:
        connection.close()


def cold_payload(key):
    """Use a processable synthetic order, including fields that must be discarded."""
    return {
        "id": key,
        "name": "#" + key,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "email": "synthetic@example.test",
        "currency": "USD",
        "total_price": "12.00",
        "financial_status": "paid",
        "fulfillment_status": "unfulfilled",
        "shipping_address": {"address1": "Synthetic discarded fixture"},
        "line_items": [{"title": "Synthetic discarded item"}],
    }


def check_receipt(key, delivery_id):
    # This runs in a separate process after the actual HTTP acknowledgment.
    from sqlalchemy import select

    from app.config import settings
    from app.db import SessionLocal
    from app.models import ActionExecution, Approval, Audit, Delivery, Order
    from app.privacy import minimized_order_payload

    if (
        os.environ.get("POPIFY_ENV") != "development"
        or settings.llm_mode != "mock"
        or settings.allow_external_ai
        or settings.openai_api_key
        or settings.shopify_admin_token
        or settings.n8n_dispatch_enabled
        or settings.shopify_webhook_secret != SIGNING_KEY
        or not re.fullmatch(r"cold-receipt-[0-9a-f]{16}-[1-6]", key)
    ):
        raise RuntimeError("Require the disposable synthetic signing fixture")
    with SessionLocal() as db:
        assert db.get_bind().dialect.name == "postgresql"
        deliveries = list(db.scalars(select(Delivery).where(Delivery.webhook_id == key)))
        assert len(deliveries) == 1
        delivery = deliveries[0]
        assert delivery.id == delivery_id and delivery.status == "received"
        assert delivery.payload == minimized_order_payload(cold_payload(key))
        assert delivery.event_id == key and delivery.shop_domain == "demo.myshopify.com"
        events = list(
            db.scalars(
                select(Audit.event).where(
                    Audit.entity_type == "delivery", Audit.entity_id == delivery_id
                )
            )
        )
        assert sorted(events) == ["delivery_received", "duplicate_delivery_ignored"]
        for model in (Order, Approval, ActionExecution):
            assert db.scalar(select(model.id).limit(1)) is None


def valid_diagnostics(sample):
    network = sample.get("network_ms")
    client = sample.get("client_phases_ms")
    server = sample.get("server")
    if not (
        number(network)
        and isinstance(client, dict)
        and set(client) == set(CLIENT_PHASES)
        and all(number(value) for value in client.values())
        and abs(sum(client.values()) - network) <= 1
        and isinstance(server, dict)
        and type(server.get("receipt_count")) is int
        and server["receipt_count"] == 1
        and type(server.get("invalid_count")) is int
        and server["invalid_count"] == 0
    ):
        return False
    first = server.get("first")
    if not isinstance(first, dict) or first.get("ordinal") != 1:
        return False
    phases = first.get("phases_ms")
    duration = first.get("duration_ms")
    return (
        number(duration)
        and isinstance(phases, dict)
        and set(phases) == set(LABELS)
        and all(number(value) for value in phases.values())
        and abs(sum(phases.values()) - duration) <= 1
        and server.get("slowest") == first
    )


def summarize(samples):
    valid = [sample["network_ms"] for sample in samples if number(sample.get("network_ms"))]
    complete = (
        len(samples) == ROUNDS
        and len(valid) == ROUNDS
        and all(
            sample.get("round") == index
            and sample.get("verified") is True
            and valid_diagnostics(sample)
            for index, sample in enumerate(samples, 1)
        )
    )
    p95 = percentile_ms(valid, 0.95) if valid else None
    phase_maxima = {}
    client_maxima = {}
    residuals = []
    for sample in samples:
        if not valid_diagnostics(sample):
            continue
        first = sample["server"]["first"]
        for maxima, phases in (
            (phase_maxima, first["phases_ms"]),
            (client_maxima, sample["client_phases_ms"]),
        ):
            for label, value in phases.items():
                if value > maxima.get(label, {}).get("duration_ms", -1):
                    maxima[label] = {"round": sample["round"], "duration_ms": value}
        # This difference is a diagnostic, not an isolated network measurement.
        residuals.append(
            {
                "round": sample["round"],
                "client_minus_server_ms": round(sample["network_ms"] - first["duration_ms"], 3),
            }
        )
    return {
        "scope": "synthetic isolated fresh API process; scheduled workloads verified separately",
        "required_rounds": ROUNDS,
        "observed_rounds": len(samples),
        "samples": samples,
        "phase_maxima": phase_maxima,
        "client_phase_maxima": client_maxima,
        "client_server_differences": residuals,
        "complete": complete,
        "network_ack_p95_ms": p95,
        "limit_ms": LIMIT_MS,
        "passed": complete and p95 is not None and p95 <= LIMIT_MS,
    }


def run():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Cold receipt restart drill is restricted to disposable GitHub CI")
    if compose("ps", "--all", "--quiet").strip():
        raise RuntimeError("Require a new disposable Compose project")
    samples = []
    report = Path("cold-receipts.json")
    try:
        compose("up", "--pull", "never", "--detach", "--wait", "--wait-timeout", "120", "db")
        compose("build", "api")
        run_id = uuid.uuid4().hex[:16]
        for index in range(1, ROUNDS + 1):
            sample = {"round": index, "network_ms": None, "verified": False}
            samples.append(sample)
            try:
                # Observe before recreating the API, so there is no new
                # diagnostic command between readiness and its first receipt.
                before_logs = compose(
                    "logs", "--no-color", "--no-log-prefix", "db", combine_logs=True
                ).splitlines()
                sample["postgres_wal_before"] = postgres_wal_observation()
                compose(
                    "up",
                    "--pull",
                    "never",
                    "--no-deps",
                    "--force-recreate",
                    "--detach",
                    "--wait",
                    "--wait-timeout",
                    "120",
                    "api",
                )
                key = f"cold-receipt-{run_id}-{index}"
                raw = json.dumps(cold_payload(key)).encode()
                headers = {
                    "Content-Type": "application/json",
                    "X-Shopify-Hmac-SHA256": base64.b64encode(
                        hmac.new(SIGNING_KEY.encode(), raw, hashlib.sha256).digest()
                    ).decode(),
                    "X-Shopify-Webhook-Id": key,
                    "X-Shopify-Event-Id": key,
                    "X-Shopify-Shop-Domain": "demo.myshopify.com",
                    "X-Shopify-Topic": "orders/create",
                }
                status, receipt, elapsed, phases = send(raw, headers)
                sample["network_ms"] = elapsed
                sample["client_phases_ms"] = phases
                # Observe immediately after the measured acknowledgement,
                # before the replay and verification transactions.
                sample["postgres_wal_after"] = postgres_wal_observation()
                after_logs = compose(
                    "logs", "--no-color", "--no-log-prefix", "db", combine_logs=True
                ).splitlines()
                if after_logs[: len(before_logs)] != before_logs:
                    raise ValueError("Database timing log history changed")
                sample["postgres_slow_statements"] = postgres_slow_statements(
                    after_logs[len(before_logs) :]
                )
                assert status == 202 and receipt["received"] is True
                delivery_id = receipt["delivery_id"]
                assert type(delivery_id) is int and delivery_id > 0
                status, replay, _, _ = send(raw, headers)
                assert status == 200 and replay == {
                    "received": True,
                    "duplicate": True,
                    "delivery_id": delivery_id,
                }
                compose(
                    "exec",
                    "-T",
                    "api",
                    "python",
                    "-m",
                    "scripts.verify_cold_receipts",
                    "--confirm-disposable",
                    "--check-receipt",
                    key,
                    str(delivery_id),
                )
                sample["verified"] = True
            except (
                OSError,
                ValueError,
                KeyError,
                AssertionError,
                http.client.HTTPException,
                subprocess.SubprocessError,
            ) as exc:
                sample["error_type"] = type(exc).__name__
            finally:
                try:
                    sample["server"] = collect(
                        compose(
                            "logs", "--no-color", "--no-log-prefix", "api", combine_logs=True
                        ).splitlines()
                    )
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    sample["diagnostic_error_type"] = type(exc).__name__
                report.write_text(json.dumps(summarize(samples), allow_nan=False) + "\n")
    finally:
        report.write_text(json.dumps(summarize(samples), allow_nan=False) + "\n")
    result = summarize(samples)
    print(json.dumps(result, allow_nan=False))
    return 0 if result["passed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable", required=True, action="store_true")
    parser.add_argument("--check-receipt", nargs=2)
    args = parser.parse_args()
    if args.check_receipt:
        check_receipt(args.check_receipt[0], int(args.check_receipt[1]))
        return 0
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
