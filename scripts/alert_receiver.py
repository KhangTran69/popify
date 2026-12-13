"""Opt-in loopback reference receiver for the durable, privacy-bounded alert contract.

A matching receipt is returned only after immutable local publication and fsync.
This is not a deployed receiver, offsite custody, or staffed response evidence.
"""

import argparse
import hashlib
import hmac
import re
from pathlib import Path

import anyio
import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from scripts.check_operations import MonitorLockBusy, exclusive_file_lock, strict_json_loads
from scripts.relay_alerts import (
    BlockedDeliveryError,
    LocalReceiptSink,
    read_receiver_token,
    remote_event_bytes,
)

MAX_BODY = 4096
FIELDS = {"event_id", "code", "severity", "transition", "observed_at_epoch"}


class ReceiptRejected(ValueError):
    def __init__(self, status):
        super().__init__("Alert receipt rejected")
        self.status = status


def accept_receipt(sink, key, raw):
    """Validate canonical wire bytes, publish immutably, then return the matching digest."""
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
        raise ReceiptRejected(400)
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= MAX_BODY:
        raise ReceiptRejected(400)
    try:
        item = strict_json_loads(raw)
        if (
            not isinstance(item, dict)
            or set(item) != FIELDS
            or item["event_id"] != key
            or remote_event_bytes(item) != raw
        ):
            raise ReceiptRejected(400)
    except (UnicodeError, BlockedDeliveryError, ValueError) as exc:
        raise ReceiptRejected(400) from exc
    try:
        if isinstance(sink, LocalReceiptSink):
            # Serialize durable publication and replay across receiver processes.
            # A competing no-clobber link can otherwise change inode metadata
            # during stable receipt verification as its temporary link is removed.
            with exclusive_file_lock(sink.directory / ".receiver.lock", wait_seconds=2):
                sink(item)
        else:
            sink(item)
    except (OSError, MonitorLockBusy) as exc:
        raise ReceiptRejected(503) from exc
    except ValueError as exc:
        # A conflicting or untrustworthy existing receipt must never be replaced.
        raise ReceiptRejected(409) from exc
    return {"event_id": key, "sha256": hashlib.sha256(raw).hexdigest()}


def single_header(request, name):
    values = request.headers.getlist(name)
    if len(values) != 1:
        raise ReceiptRejected(400)
    return values[0]


def make_app(directory, token):
    if not isinstance(token, str) or not re.fullmatch(
        r"[A-Za-z0-9._~+/-]{16,512}={0,2}", token
    ):
        raise ValueError("Invalid receiver credential")
    sink = LocalReceiptSink(directory)
    expected = ("Bearer " + token).encode("ascii")

    async def receive(request: Request):
        try:
            authorization = request.headers.getlist("authorization")
            if len(authorization) != 1 or not hmac.compare_digest(
                authorization[0].encode("latin-1"), expected
            ):
                raise ReceiptRejected(401)
            if request.url.query or request.headers.getlist("transfer-encoding"):
                raise ReceiptRejected(400)
            if single_header(request, "content-type") != "application/json":
                raise ReceiptRejected(415)
            key = single_header(request, "idempotency-key")
            length = single_header(request, "content-length")
            if (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 4
                or not 1 <= int(length) <= MAX_BODY
            ):
                raise ReceiptRejected(400)
            raw = bytearray()
            with anyio.fail_after(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > int(length):
                        raise ReceiptRejected(400)
                    raw.extend(chunk)
            if len(raw) != int(length):
                raise ReceiptRejected(400)
            receipt = await run_in_threadpool(accept_receipt, sink, key, bytes(raw))
        except ReceiptRejected as exc:
            return JSONResponse({"status": "rejected"}, status_code=exc.status)
        except (TimeoutError, ClientDisconnect):
            return JSONResponse({"status": "unavailable"}, status_code=408)
        return JSONResponse(receipt, status_code=201)

    app = Starlette(routes=[Route("/alerts", receive, methods=["POST"])])
    app.router.redirect_slashes = False
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt-dir", required=True, type=Path)
    parser.add_argument("--receiver-token-file", required=True)
    parser.add_argument("--cert-file", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Require a nonprivileged port")
    app = make_app(args.receipt_dir, read_receiver_token(args.receiver_token_file))
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=args.port,
        ssl_certfile=args.cert_file,
        ssl_keyfile=args.key_file,
        proxy_headers=False,
        access_log=False,
        limit_concurrency=16,
        timeout_keep_alive=2,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
