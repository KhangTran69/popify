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


def compose(*args, combine_logs=False):
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combine_logs else subprocess.PIPE,
        text=True,
        timeout=300,
        check=True,
    ).stdout


def send(raw, headers):
    connection = http.client.HTTPConnection("127.0.0.1", 8001, timeout=10)
    started = time.monotonic()
    try:
        connection.request("POST", "/webhooks/shopify/orders", body=raw, headers=headers)
        response = connection.getresponse()
        body = response.read()
        elapsed = (time.monotonic() - started) * 1000
        return response.status, json.loads(body), elapsed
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


def summarize(samples):
    valid = [sample["network_ms"] for sample in samples if number(sample.get("network_ms"))]
    complete = (
        len(samples) == ROUNDS
        and len(valid) == ROUNDS
        and all(
            sample.get("round") == index
            and sample.get("verified") is True
            and sample.get("server", {}).get("receipt_count") == 1
            and sample.get("server", {}).get("invalid_count") == 0
            for index, sample in enumerate(samples, 1)
        )
    )
    p95 = percentile_ms(valid, 0.95) if valid else None
    phase_maxima = {}
    for sample in samples:
        server = sample.get("server", {})
        if server.get("receipt_count") != 1 or server.get("invalid_count") != 0:
            continue
        first = server.get("first") or {}
        phases = first.get("phases_ms") or {}
        for label in LABELS:
            value = phases.get(label)
            if number(value) and value > phase_maxima.get(label, {}).get("duration_ms", -1):
                phase_maxima[label] = {"round": sample["round"], "duration_ms": value}
    return {
        "scope": "synthetic isolated fresh API process; scheduled workloads verified separately",
        "required_rounds": ROUNDS,
        "observed_rounds": len(samples),
        "samples": samples,
        "phase_maxima": phase_maxima,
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
                status, receipt, elapsed = send(raw, headers)
                sample["network_ms"] = elapsed
                assert status == 202 and receipt["received"] is True
                delivery_id = receipt["delivery_id"]
                assert type(delivery_id) is int and delivery_id > 0
                status, replay, _ = send(raw, headers)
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
