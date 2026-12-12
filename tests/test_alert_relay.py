import json

import pytest

from scripts.check_operations import update_outbox
from scripts.relay_alerts import LocalReceiptSink, relay_pending


def sample_outbox(path):
    return update_outbox(
        path,
        {
            "status": "attention",
            "alerts": [
                {
                    "code": "orders_overdue",
                    "severity": "warning",
                    "message": "Synthetic",
                    "action": "Inspect",
                },
                {
                    "code": "support_overdue",
                    "severity": "warning",
                    "message": "Synthetic",
                    "action": "Inspect",
                },
            ],
        },
    )


def test_receiver_failure_and_crash_replay(tmp_path):
    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)

    def interrupted(event):
        sink(event)
        raise OSError("synthetic crash before acknowledgement")

    with pytest.raises(OSError):
        relay_pending(path, interrupted)
    assert update_outbox(path) == events
    first_receipt = receipts / (events[0]["event_id"] + ".json")
    before = first_receipt.stat().st_ino
    assert relay_pending(path, sink, limit=1) == 1
    assert first_receipt.stat().st_ino == before
    assert json.loads(first_receipt.read_text()) == events[0]
    assert update_outbox(path) == events[1:]
    assert relay_pending(path, sink) == 1
    assert update_outbox(path) == []
    assert len(list(receipts.glob("*.json"))) == 2


def test_conflicting_receipt_preserves_event(tmp_path):
    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)
    conflicting = receipts / (events[0]["event_id"] + ".json")
    conflicting.write_text("{}")
    conflicting.chmod(0o600)
    with pytest.raises(ValueError, match="Conflicting"):
        relay_pending(path, sink)
    assert update_outbox(path) == events
    assert conflicting.read_text() == "{}"


def test_receipt_sink_rejects_shared_directory(tmp_path):
    import pytest

    from scripts.relay_alerts import LocalReceiptSink

    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="owner-only state directory"):
        LocalReceiptSink(directory)


def test_retry_backoff_survives_restart_and_preserves_order(tmp_path):
    from scripts.relay_alerts import TemporaryDeliveryError, relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    clock = [1000]
    attempts = []

    def unavailable(event):
        attempts.append(event["event_id"])
        raise TemporaryDeliveryError("private provider detail")

    first = relay_with_retry(path, unavailable, now=lambda: clock[0])
    assert first["status"] == "temporary_failure"
    assert first["attempts"] == 1 and first["next_attempt_epoch"] == 1005
    assert update_outbox(path) == events
    assert relay_with_retry(path, unavailable, now=lambda: clock[0])["status"] == "deferred"
    assert attempts == [events[0]["event_id"]]
    clock[0] = 1005
    second = relay_with_retry(path, unavailable, now=lambda: clock[0])
    assert second["attempts"] == 2 and second["next_attempt_epoch"] == 1015
    clock[0] = 1015
    delivered = []
    result = relay_with_retry(path, lambda e: delivered.append(e["event_id"]), now=lambda: clock[0])
    assert result["status"] == "clear" and result["delivered"] == 2
    assert delivered == [e["event_id"] for e in events]
    assert update_outbox(path) == []


def test_blocked_receiver_requires_explicit_resume(tmp_path):
    from scripts.relay_alerts import BlockedDeliveryError, relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    seen = []

    def conflict(event):
        raise BlockedDeliveryError("conflicting receipt")

    assert relay_with_retry(path, conflict)["status"] == "blocked"
    assert relay_with_retry(path, seen.append)["status"] == "blocked"
    assert seen == [] and update_outbox(path) == events
    assert relay_with_retry(path, seen.append, retry_blocked=True)["delivered"] == 2
    assert seen == events


def test_crash_after_receipt_replays_same_id_after_backoff(tmp_path):
    from scripts.relay_alerts import relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)

    def crash(event):
        sink(event)
        raise RuntimeError("synthetic process interruption")

    with pytest.raises(RuntimeError):
        relay_with_retry(path, crash, now=lambda: 1000)
    assert update_outbox(path) == events
    assert relay_with_retry(path, sink, now=lambda: 1001)["status"] == "deferred"
    assert relay_with_retry(path, sink, now=lambda: 1005)["delivered"] == 2
    assert len(list(receipts.glob("*.json"))) == 2


def test_https_sink_requires_matching_receipt_and_never_follows_redirect(tmp_path, monkeypatch):
    import hashlib

    from scripts import relay_alerts as relay

    event = sample_outbox(tmp_path / "outbox.json")[0]
    receipt = json.dumps(
        {
            "event_id": event["event_id"],
            "sha256": hashlib.sha256(relay.remote_event_bytes(event)).hexdigest(),
        }
    ).encode()
    requests = []
    status = [201]
    body = [receipt]
    short = [False]

    class Response:
        @property
        def status(self):
            return status[0]

        def getheader(self, key, default=None):
            return str(len(body[0]) + int(short[0])) if key == "Content-Length" else default

        def getheaders(self):
            return [("Content-Length", str(len(body[0]) + int(short[0])))]

        def read(self, count):
            return body[0][:count]

    class Connection:
        def __init__(self, host, port, **kwargs):
            assert host == "receiver.example.test" and port == 443
            assert kwargs["context"].check_hostname and kwargs["timeout"] == 5

        def request(self, method, path, body, headers):
            requests.append((method, path, headers["Idempotency-Key"]))

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(relay.http.client, "HTTPSConnection", Connection)
    sink = relay.HTTPSReceiptSink("https://receiver.example.test/alerts", "synthetic-token-123456")
    sink(event)
    short[0] = True
    with pytest.raises(relay.TemporaryDeliveryError, match="Incomplete"):
        sink(event)
    short[0] = False
    status[0] = 503
    with pytest.raises(relay.TemporaryDeliveryError):
        sink(event)
    status[0] = 302
    with pytest.raises(relay.BlockedDeliveryError):
        sink(event)
    status[0] = 200
    body[0] = b"{}"
    with pytest.raises(relay.BlockedDeliveryError):
        sink(event)
    assert requests == [("POST", "/alerts", event["event_id"])] * 5
    with pytest.raises(ValueError):
        relay.HTTPSReceiptSink("http://receiver.example.test/alerts", "synthetic-token-123456")


def test_corrupt_retry_state_and_concurrent_relay_fail_closed(tmp_path):
    from scripts import relay_alerts as relay

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    retry_path = path.with_name(path.name + ".retry.json")
    retry_path.write_text("{}")
    retry_path.chmod(0o600)
    with pytest.raises(ValueError, match="Invalid relay retry state"):
        relay.relay_with_retry(path, lambda e: pytest.fail("must not send"))
    assert update_outbox(path) == events
    retry_path.unlink()
    with (
        relay.exclusive_file_lock(path.with_name(path.name + ".relay.lock"), wait_seconds=0),
        pytest.raises(ValueError, match="busy"),
    ):
        relay.relay_with_retry(path, lambda e: pytest.fail("must not send"))
    assert update_outbox(path) == events


def test_real_loopback_tls_ambiguous_delivery_and_private_projection(tmp_path):
    import hashlib
    import shutil
    import ssl
    import subprocess
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from scripts import relay_alerts as relay

    if not shutil.which("openssl"):
        pytest.fail("The TLS integration fixture requires openssl")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
    )
    path = tmp_path / "outbox.json"
    event = sample_outbox(path)[0]
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)
    requests = []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            item = json.loads(data)
            requests.append((self.headers["Idempotency-Key"], item, data))
            sink(item)
            if len(requests) == 1:
                # Durable receipt exists, but the sender sees a broken connection.
                self.close_connection = True
                return
            response = json.dumps(
                {"event_id": item["event_id"], "sha256": hashlib.sha256(data).hexdigest()}
            ).encode()
            self.send_response(201)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = HTTPServer(("127.0.0.1", 0), Receiver)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"https://127.0.0.1:{server.server_port}/alerts"
        receiver = relay.HTTPSReceiptSink(url, "synthetic-token-123456", ca_file=cert)
        binding_key = b"b" * 32
        result = relay.relay_with_retry(
            path,
            receiver,
            limit=1,
            now=lambda: 1000,
            record_delivery_evidence=True,
            delivery_binding_key=binding_key,
        )
        assert result["status"] == "temporary_failure" and len(requests) == 1
        from scripts.delivery_evidence import (
            evidence_path,
            https_endpoint,
            inspect,
            receiver_binding,
        )

        assert not evidence_path(path).exists()
        assert update_outbox(path)[0] == event
        result = relay.relay_with_retry(
            path,
            receiver,
            limit=1,
            now=lambda: 1005,
            record_delivery_evidence=True,
            delivery_binding_key=binding_key,
        )
        assert result["delivered"] == 1 and len(requests) == 2
        assert inspect(path, "https", 1005, 60) == {
            "status": "unobserved",
            "kind": "https",
            "age_seconds": None,
        }
        assert inspect(path, "local", 1005, 60)["status"] == "unobserved"
        assert event["event_id"] not in evidence_path(path).read_text()
        expected = receiver_binding(binding_key, https_endpoint(url))
        assert inspect(path, "https", 1005, 60, expected_binding=expected)["status"] == "observed"
        different = receiver_binding(binding_key, https_endpoint(url + "-changed"))
        assert (
            inspect(path, "https", 1005, 60, expected_binding=different)["status"] == "unobserved"
        )
        assert url not in evidence_path(path).read_text()
        assert expected not in json.dumps(inspect(path, "https", 1005, 60))
        assert requests[0] == requests[1]
        assert set(requests[0][1]) == {
            "event_id",
            "code",
            "severity",
            "transition",
            "observed_at_epoch",
        }
        assert len(list(receipts.glob("*.json"))) == 1
        assert b"Synthetic" not in requests[0][2] and b"Inspect" not in requests[0][2]
        untrusted = relay.HTTPSReceiptSink(url, "synthetic-token-123456")
        with pytest.raises(relay.BlockedDeliveryError, match="TLS verification"):
            untrusted(event)
        assert len(requests) == 2
        with pytest.raises(relay.BlockedDeliveryError):
            receiver({**event, "code": "unknown_external_code"})
        assert len(requests) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_clock_rollback_bounds_persistent_retry_delay(tmp_path):
    from scripts.relay_alerts import TemporaryDeliveryError, relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    attempts = []

    def unavailable(event):
        attempts.append(event["event_id"])
        raise TemporaryDeliveryError("synthetic outage")

    first = relay_with_retry(path, unavailable, now=lambda: 10000)
    assert first["next_attempt_epoch"] == 10005
    rolled_back = relay_with_retry(path, unavailable, now=lambda: 1000)
    assert rolled_back["status"] == "deferred"
    assert rolled_back["next_attempt_epoch"] == 1300
    assert attempts == [events[0]["event_id"]]
    assert relay_with_retry(path, unavailable, now=lambda: 1299)["status"] == "deferred"
    assert relay_with_retry(path, unavailable, now=lambda: 1300)["attempts"] == 2
    assert update_outbox(path) == events


def test_retry_state_boolean_version_rejected(tmp_path):
    from scripts.relay_alerts import relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    retry = path.with_name(path.name + ".retry.json")
    retry.write_text('{"version": true}')
    retry.chmod(0o600)
    with pytest.raises(ValueError, match="Invalid relay retry state"):
        relay_with_retry(path, lambda event: pytest.fail("unexpected delivery"))
    assert update_outbox(path) == events


def test_relay_respects_manual_acknowledgement_before_next_event(tmp_path):
    from scripts.relay_alerts import relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    delivered = []

    def sink(event):
        delivered.append(event)
        if event == events[0]:
            update_outbox(path, acknowledge=events[1]["event_id"])

    result = relay_with_retry(path, sink)
    assert delivered == events[:1]
    assert result["delivered"] == 1 and result["pending_count"] == 0


def test_total_acknowledgement_deadline_retains_head_and_timer_state(tmp_path, monkeypatch):
    import signal
    import time

    from scripts import relay_alerts as relay

    path = tmp_path / "outbox.json"
    event = sample_outbox(path)[0]
    sink = relay.HTTPSReceiptSink(
        "https://receiver.example.test/alerts", "synthetic-token-123456", deadline_seconds=1
    )
    previous = signal.getsignal(signal.SIGALRM)

    def delayed(_event):
        time.sleep(5)

    monkeypatch.setattr(sink, "deliver", delayed)
    started = time.monotonic()
    result = relay.relay_with_retry(path, sink, limit=1, now=lambda: 1000)
    assert time.monotonic() - started < 4
    assert result["status"] == "temporary_failure"
    assert update_outbox(path)[0] == event
    assert signal.getsignal(signal.SIGALRM) == previous
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_duplicate_content_length_receipt_is_blocked(tmp_path, monkeypatch):
    from scripts import relay_alerts as relay

    event = sample_outbox(tmp_path / "outbox.json")[0]

    class Response:
        status = 200

        def getheader(self, key, default=None):
            return "2" if key == "Content-Length" else default

        def getheaders(self):
            return [("Content-Length", "2"), ("content-length", "2")]

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            pass

        def getresponse(self):
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(relay.http.client, "HTTPSConnection", Connection)
    sink = relay.HTTPSReceiptSink("https://receiver.example.test/alerts", "synthetic-token-123456")
    with pytest.raises(relay.BlockedDeliveryError, match="Ambiguous"):
        sink(event)


def test_receiver_token_refuses_hardlinked_credentials(tmp_path):
    import os

    from scripts.relay_alerts import read_receiver_token

    token = tmp_path / "token"
    token.write_text("synthetic-credential\n", encoding="ascii")
    token.chmod(0o600)
    alias = tmp_path / "alias"
    os.link(token, alias)
    with pytest.raises(ValueError, match="owner-only regular state file"):
        read_receiver_token(token)
    alias.unlink()
    assert read_receiver_token(token) == "synthetic-credential"


def test_local_receipt_replays_after_interrupted_link_publication(tmp_path):
    import os

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    sink = LocalReceiptSink(directory)
    sink(events[0])
    receipt = directory / (events[0]["event_id"] + ".json")
    temporary = directory / ".receipt-interrupted"
    os.link(receipt, temporary)
    before = receipt.read_bytes()
    assert relay_pending(path, sink, limit=1) == 1
    assert receipt.read_bytes() == temporary.read_bytes() == before
    assert update_outbox(path) == events[1:]


@pytest.mark.parametrize("retry_enabled", [False, True])
def test_receipt_cannot_acknowledge_changed_event_content(tmp_path, retry_enabled):
    from scripts.check_operations import atomic_write, locked_state
    from scripts.relay_alerts import relay_with_retry

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)

    def accepted_then_changed(event):
        sink(event)
        with locked_state(path) as (target, data):
            data["pending"][0]["action"] = "Different saved action"
            atomic_write(target, data)

    with pytest.raises(ValueError, match="changed before acknowledgement"):
        if retry_enabled:
            relay_with_retry(path, accepted_then_changed, now=lambda: 1000)
        else:
            relay_pending(path, accepted_then_changed)
    saved = update_outbox(path)
    assert saved[0] == {**events[0], "action": "Different saved action"}
    assert saved[1:] == events[1:]
    receipt = receipts / (events[0]["event_id"] + ".json")
    assert json.loads(receipt.read_text()) == events[0]
    if retry_enabled:
        with pytest.raises(ValueError, match="no longer matches durable retry"):
            relay_with_retry(path, lambda event: pytest.fail("must not resend"), now=lambda: 1005)
    assert update_outbox(path) == saved


def test_legacy_retry_state_can_resume_and_upgrade_without_changing_event(tmp_path):
    from scripts.check_operations import atomic_write
    from scripts.relay_alerts import TemporaryDeliveryError, event_digest, relay_with_retry

    path = tmp_path / "outbox.json"
    event = sample_outbox(path)[0]
    retry_path = path.with_name(path.name + ".retry.json")
    atomic_write(
        retry_path,
        {
            "version": 1,
            "event_id": event["event_id"],
            "attempts": 1,
            "next_attempt_epoch": 1005,
            "reason": "temporary",
        },
    )

    def unavailable(_event):
        raise TemporaryDeliveryError("synthetic")

    assert relay_with_retry(path, unavailable, now=lambda: 1005)["attempts"] == 2
    retry = json.loads(retry_path.read_text())
    assert retry["version"] == 2 and retry["event_sha256"] == event_digest(event)
    assert update_outbox(path)[0] == event


def test_bound_outbox_rejects_receiver_switch_and_downgrade_after_interruption(
    tmp_path, monkeypatch
):
    from scripts import relay_alerts as relay

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)
    key = b"k" * 32
    original = relay.HTTPSReceiptSink("https://receiver.example.test/alerts", "synthetic-token-123")
    different = relay.HTTPSReceiptSink("https://other.example.test/alerts", "synthetic-token-123")
    sent = []

    def deliver(sink, event):
        sent.append((sink.host, event["event_id"]))
        if len(sent) == 1:
            raise RuntimeError("Synthetic interruption after acceptance")

    monkeypatch.setattr(relay.HTTPSReceiptSink, "__call__", deliver)
    options = {"record_delivery_evidence": True, "delivery_binding_key": key}
    with pytest.raises(RuntimeError, match="interruption"):
        relay.relay_with_retry(path, original, now=lambda: 1000, **options)
    for sink, configuration in ((different, options), (original, {})):
        with pytest.raises(ValueError, match="durable selection"):
            relay.relay_with_retry(path, sink, now=lambda: 1005, **configuration)
    with pytest.raises(ValueError, match="durable selection"):
        relay.relay_pending(path, lambda event: pytest.fail("Must not send"))
    from scripts.delivery_evidence import selection_path

    selection = selection_path(path)
    saved_selection = selection.read_bytes()
    selection.unlink()
    with pytest.raises(ValueError, match="retry evidence"):
        relay.relay_with_retry(path, original, now=lambda: 1005)
    with pytest.raises(ValueError, match="retry evidence"):
        relay.relay_pending(path, lambda event: pytest.fail("Must not send"))
    # A missing selection cannot be silently repaired even with the same key.
    with pytest.raises(ValueError, match="unresolved legacy delivery"):
        relay.relay_with_retry(path, original, now=lambda: 1005, **options)
    selection.write_bytes(saved_selection)
    selection.chmod(0o600)
    assert sent == [(original.host, events[0]["event_id"])]
    assert update_outbox(path) == events
    assert relay.relay_with_retry(path, original, now=lambda: 1005, **options)["delivered"] == 2
    assert sent[1:] == [(original.host, event["event_id"]) for event in events]
    with pytest.raises(ValueError, match="bound receipt"):
        relay.relay_with_retry(path, different, now=lambda: 1006, **options)


def test_cannot_assign_unresolved_legacy_retry_to_selected_receiver(tmp_path):
    from scripts import relay_alerts as relay

    path = tmp_path / "outbox.json"
    events = sample_outbox(path)

    def unavailable(event):
        raise relay.TemporaryDeliveryError("Synthetic legacy failure")

    assert (
        relay.relay_with_retry(path, unavailable, now=lambda: 1000)["status"] == "temporary_failure"
    )
    sink = relay.HTTPSReceiptSink("https://receiver.example.test/alerts", "synthetic-token-123")
    with pytest.raises(ValueError, match="unresolved legacy delivery"):
        relay.relay_with_retry(
            path,
            sink,
            now=lambda: 1005,
            record_delivery_evidence=True,
            delivery_binding_key=b"k" * 32,
        )
    assert update_outbox(path) == events


def test_manual_ack_cannot_bypass_selected_receiver(tmp_path, capsys):
    from scripts.check_operations import main
    from scripts.delivery_evidence import enforce_selection

    outbox = tmp_path / "outbox.json"
    event = update_outbox(
        outbox,
        {
            "status": "attention",
            "alerts": [
                {
                    "code": "orders_overdue",
                    "severity": "warning",
                    "message": "Synthetic queue delay.",
                    "action": "Inspect the queue.",
                }
            ],
        },
    )[0]
    enforce_selection(outbox, "a" * 64, initialize=True)
    before = outbox.read_bytes()
    assert main(["--outbox-file", str(outbox), "--ack-event", event["event_id"]]) == 2
    assert outbox.read_bytes() == before
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
