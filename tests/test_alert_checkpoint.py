import json
from contextlib import contextmanager

import pytest

from scripts import alert_checkpoint
from scripts.alert_checkpoint import (
    authorize_resume,
    capture,
    publish_checkpoint,
    restore,
    validate_checkpoint,
)
from scripts.alert_receiver import accept_receipt
from scripts.check_operations import manual_acknowledge, update_outbox
from scripts.delivery_evidence import inspect, receiver_binding, record, restore_hold_path
from scripts.relay_alerts import (
    HTTPSReceiptSink,
    LocalReceiptSink,
    TemporaryDeliveryError,
    relay_pending,
    relay_with_retry,
    remote_event_bytes,
)


def test_host_loss_preserves_bound_pending_receipt_and_retry(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    outbox = source / "outbox.json"
    first = update_outbox(
        outbox,
        {
            "status": "attention",
            "alerts": [
                {
                    "code": "orders_overdue",
                    "severity": "warning",
                    "message": "Synthetic queue",
                    "action": "Inspect",
                }
            ],
        },
    )[0]
    receipt_dir = tmp_path / "receiver"
    receipt_dir.mkdir(mode=0o700)
    sink = HTTPSReceiptSink("https://example.test/alerts", "synthetic-token-123456")
    binding_key = b"b" * 32
    attempts = []

    def interrupted(event):
        accept_receipt(LocalReceiptSink(receipt_dir), event["event_id"], remote_event_bytes(event))
        attempts.append(event["event_id"])
        raise TemporaryDeliveryError("Synthetic lost acknowledgement")

    monkeypatch.setattr(sink, "deliver", interrupted)
    binding = receiver_binding(binding_key, (sink.host, sink.port, sink.path))
    options = {"record_delivery_evidence": True, "delivery_binding_key": binding_key}
    assert relay_with_retry(outbox, sink, now=lambda: 1000, **options)["status"] == (
        "temporary_failure"
    )
    record(outbox, "https", 999, binding=binding)
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish_checkpoint(outbox, checkpoint)
    with pytest.raises(FileExistsError):
        publish_checkpoint(outbox, checkpoint)
    original = capture(outbox)
    target = tmp_path / "restored"
    result = restore(checkpoint, digest, target)
    assert result["receiver_bound"] and result["relay_held"]
    restored = target / "outbox.json"
    assert update_outbox(restored) == [first]
    with pytest.raises(ValueError, match="release of restored custody hold"):
        capture(restored)
    blocked_snapshot = tmp_path / "held-checkpoint.json"
    with pytest.raises(ValueError, match="release of restored custody hold"):
        publish_checkpoint(restored, blocked_snapshot)
    assert not blocked_snapshot.exists()
    with pytest.raises(ValueError):
        restore(checkpoint, digest, target)

    assert inspect(restored, "https", 1000, 60, expected_binding=binding)["status"] == "unobserved"
    with pytest.raises(ValueError, match="custody authorization"):
        relay_with_retry(restored, sink, now=lambda: 1005, **options)
    with pytest.raises(ValueError, match="custody authorization"):
        manual_acknowledge(restored, first["event_id"])
    for wrong_digest, wrong_binding in (("0" * 64, binding), (digest, "0" * 64)):
        with pytest.raises(ValueError):
            authorize_resume(restored, wrong_digest, wrong_binding, confirm_custody=True, now=1001)
    with pytest.raises(ValueError):
        authorize_resume(restored, digest, binding)
    assert (
        authorize_resume(restored, digest, binding, confirm_custody=True, now=1001)["status"]
        == "resume_authorized"
    )
    assert inspect(restored, "https", 1001, 60, expected_binding=binding)["status"] == "unobserved"
    assert json.loads(capture(restored))["retry"] == json.loads(original)["retry"]

    # Only the original receiver can receive the restored immutable event.
    wrong = HTTPSReceiptSink("https://other.example.test/alerts", "synthetic-token-123456")
    with pytest.raises(ValueError):
        relay_with_retry(restored, wrong, now=lambda: 1005, **options)
    assert update_outbox(restored) == [first]

    def accepted(event):
        attempts.append(event["event_id"])
        accept_receipt(LocalReceiptSink(receipt_dir), event["event_id"], remote_event_bytes(event))

    monkeypatch.setattr(sink, "deliver", accepted)
    assert relay_with_retry(restored, sink, now=lambda: 1004, **options)["status"] == "deferred"
    assert relay_with_retry(restored, sink, now=lambda: 1005, **options)["delivered"] == 1
    assert attempts == [first["event_id"]] * 2
    assert len(list(receipt_dir.glob("*.json"))) == 1
    assert update_outbox(restored) == []
    assert inspect(restored, "https", 1005, 60, expected_binding=binding)["status"] == "observed"
    assert update_outbox(outbox) == [first]
    assert not (target / "outbox.json.relay.heartbeat.json").exists()


def test_checkpoint_rejects_corruption_and_missing_source(tmp_path):
    outbox = tmp_path / "outbox.json"
    checkpoint = tmp_path / "checkpoint.json"
    with pytest.raises(ValueError):
        publish_checkpoint(outbox, checkpoint)
    update_outbox(outbox, {"status": "healthy", "alerts": []})
    digest = publish_checkpoint(outbox, checkpoint)
    value = json.loads(checkpoint.read_bytes())
    value["outbox"]["pending"] = [{"event_id": "bad"}]
    with pytest.raises(ValueError):
        validate_checkpoint(value)
    checkpoint.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        restore(checkpoint, digest, tmp_path / "restore")
    assert not (tmp_path / "restore").exists()


def test_local_restore_requires_verified_local_retry_relay(tmp_path, monkeypatch):
    source = tmp_path / "outbox.json"
    event = update_outbox(
        source,
        {
            "status": "attention",
            "alerts": [
                {
                    "code": "orders_overdue",
                    "severity": "warning",
                    "message": "Synthetic queue",
                    "action": "Inspect",
                }
            ],
        },
    )[0]
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish_checkpoint(source, checkpoint)
    target = tmp_path / "restored"
    restore(checkpoint, digest, target)
    outbox = target / "outbox.json"
    authorize_resume(outbox, digest, None, confirm_custody=True, now=1000)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    local = LocalReceiptSink(receipts)
    https = HTTPSReceiptSink("https://example.test/alerts", "synthetic-token-123456")

    def unexpected(_event):
        pytest.fail("Restored local custody attempted an unbound HTTPS request")

    monkeypatch.setattr(https, "deliver", unexpected)
    with pytest.raises(ValueError, match="verified receipt delivery"):
        relay_with_retry(outbox, https, record_delivery_evidence=True)
    with pytest.raises(ValueError, match="verified receipt delivery"):
        relay_with_retry(outbox, local)
    with pytest.raises(ValueError, match="retry relay"):
        relay_pending(outbox, local)
    with pytest.raises(ValueError, match="ID-only acknowledgement"):
        manual_acknowledge(outbox, event["event_id"])
    assert update_outbox(outbox) == [event]
    assert not list(receipts.glob("*.json"))
    assert (
        relay_with_retry(outbox, local, now=lambda: 1001, record_delivery_evidence=True)[
            "delivered"
        ]
        == 1
    )
    assert inspect(outbox, "local", 1001, 60)["status"] == "observed"
    assert update_outbox(outbox) == []


def test_checkpoint_rejects_retry_for_later_pending_event(tmp_path):
    from scripts.relay_alerts import event_digest

    outbox = tmp_path / "outbox.json"
    events = update_outbox(
        outbox,
        {
            "status": "attention",
            "alerts": [
                {
                    "code": code,
                    "severity": "warning",
                    "message": "Synthetic queue",
                    "action": "Inspect",
                }
                for code in ("orders_overdue", "support_overdue")
            ],
        },
    )
    assert len(events) == 2
    value = json.loads(capture(outbox))
    value["retry"] = {
        "version": 2,
        "event_id": events[1]["event_id"],
        "event_sha256": event_digest(events[1]),
        "attempts": 1,
        "next_attempt_epoch": 1005,
        "reason": "in_flight",
    }
    with pytest.raises(ValueError, match="non-head"):
        validate_checkpoint(value)


def test_unbound_https_history_cannot_authorize_local_custody(tmp_path):
    source = tmp_path / "outbox.json"
    update_outbox(source, {"status": "healthy", "alerts": []})
    record(source, "https", 999)
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish_checkpoint(source, checkpoint)
    target = tmp_path / "restored"
    restore(checkpoint, digest, target)
    with pytest.raises(ValueError, match="HTTPS delivery"):
        authorize_resume(target / "outbox.json", digest, None, confirm_custody=True, now=1000)


def test_capture_rejects_sender_directory_replacement(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    outbox = source / "outbox.json"
    update_outbox(outbox, {"status": "healthy", "alerts": []})
    original_lock = alert_checkpoint.locked_state

    @contextmanager
    def replace_directory(path):
        with original_lock(path) as state:
            if path == outbox:
                source.rename(tmp_path / "original")
                source.mkdir(mode=0o700)
            yield state

    monkeypatch.setattr(alert_checkpoint, "locked_state", replace_directory)
    with pytest.raises(ValueError, match="directory identity changed"):
        capture(outbox)
    assert not list(source.iterdir())


def test_publish_rejects_replaced_destination_after_capture(tmp_path, monkeypatch):
    outbox = tmp_path / "outbox.json"
    update_outbox(outbox, {"status": "healthy", "alerts": []})
    destination = tmp_path / "staging"
    destination.mkdir(mode=0o700)
    original_capture = alert_checkpoint.capture

    def replace_directory(path):
        raw = original_capture(path)
        destination.rename(tmp_path / "original-staging")
        destination.mkdir(mode=0o700)
        return raw

    monkeypatch.setattr(alert_checkpoint, "capture", replace_directory)
    with pytest.raises(ValueError, match="directory identity changed"):
        publish_checkpoint(outbox, destination / "checkpoint.json")
    assert not list(destination.iterdir())
    assert not list((tmp_path / "original-staging").iterdir())


@pytest.mark.parametrize("damage", ["malformed", "wrong_receiver"])
def test_released_restore_capture_refuses_conflicting_hold(tmp_path, damage):
    source = tmp_path / "outbox.json"
    update_outbox(source, {"status": "healthy", "alerts": []})
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish_checkpoint(source, checkpoint)
    target = tmp_path / "restored"
    restore(checkpoint, digest, target)
    outbox = target / "outbox.json"
    authorize_resume(outbox, digest, None, confirm_custody=True, now=1000)
    hold_path = restore_hold_path(outbox)
    hold = json.loads(hold_path.read_bytes())
    if damage == "malformed":
        hold["version"] = 999
        expected = "Invalid restored alert handoff hold"
    else:
        hold["receiver_binding"] = "a" * 64
        expected = "Checkpoint receiver differs from restored custody hold"
    hold_path.write_text(json.dumps(hold))
    with pytest.raises(ValueError, match=expected):
        capture(outbox)
