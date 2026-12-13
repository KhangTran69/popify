import json

import pytest

from scripts.alert_checkpoint import capture, publish_checkpoint, restore, validate_checkpoint
from scripts.alert_receiver import accept_receipt
from scripts.check_operations import update_outbox
from scripts.relay_alerts import (
    HTTPSReceiptSink,
    LocalReceiptSink,
    TemporaryDeliveryError,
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
    options = {"record_delivery_evidence": True, "delivery_binding_key": binding_key}
    assert relay_with_retry(outbox, sink, now=lambda: 1000, **options)["status"] == (
        "temporary_failure"
    )
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish_checkpoint(outbox, checkpoint)
    with pytest.raises(FileExistsError):
        publish_checkpoint(outbox, checkpoint)
    original = capture(outbox)
    target = tmp_path / "restored"
    assert restore(checkpoint, digest, target)["receiver_bound"]
    restored = target / "outbox.json"
    assert update_outbox(restored) == [first]
    assert json.loads(capture(restored))["retry"] == json.loads(original)["retry"]
    with pytest.raises(ValueError):
        restore(checkpoint, digest, target)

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
