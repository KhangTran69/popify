import hashlib
import json

import pytest

from scripts.alert_checkpoint import authorize_resume, publish_checkpoint, restore
from scripts.alert_receiver import ReceiptRejected, accept_receipt
from scripts.check_operations import update_outbox
from scripts.delivery_evidence import receiver_binding
from scripts.receiver_checkpoint import capture, publish
from scripts.receiver_checkpoint import restore as restore_receiver
from scripts.relay_alerts import (
    HTTPSReceiptSink,
    LocalReceiptSink,
    TemporaryDeliveryError,
    relay_with_retry,
    remote_event_bytes,
)

BINDING = "a" * 64


def event():
    return {
        "event_id": "b" * 32,
        "code": "orders_overdue",
        "severity": "warning",
        "transition": "opened",
        "observed_at_epoch": 1000,
    }


def test_receiver_checkpoint_refuses_changed_custody_or_receipts(tmp_path):
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    item = event()
    raw = remote_event_bytes(item)
    accept_receipt(LocalReceiptSink(source), item["event_id"], raw)
    checkpoint = tmp_path / "checkpoint.json"
    digest = publish(source, checkpoint, BINDING)
    with pytest.raises(FileExistsError):
        publish(source, checkpoint, BINDING)
    with pytest.raises(ValueError):
        restore_receiver(checkpoint, digest, "c" * 64, tmp_path / "wrong")
    with pytest.raises(ValueError):
        restore_receiver(checkpoint, "0" * 64, BINDING, tmp_path / "wrong")
    assert not (tmp_path / "wrong").exists()
    target = tmp_path / "restored"
    result = restore_receiver(checkpoint, digest, BINDING, target)
    assert result["receipt_count"] == 1 and not result["external_acceptance"]
    receipt = target / (item["event_id"] + ".json")
    identity = receipt.stat().st_ino
    assert receipt.read_bytes() == raw
    assert accept_receipt(LocalReceiptSink(target), item["event_id"], raw) == {
        "event_id": item["event_id"],
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert receipt.stat().st_ino == identity
    with pytest.raises(ReceiptRejected):
        accept_receipt(
            LocalReceiptSink(target),
            item["event_id"],
            remote_event_bytes({**item, "transition": "resolved"}),
        )
    with pytest.raises(ValueError):
        restore_receiver(checkpoint, digest, BINDING, target)


@pytest.mark.parametrize("damage", ["unknown", "partial", "noncanonical", "wrong_name"])
def test_receiver_inventory_rejects_unverified_storage(tmp_path, damage):
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    item = event()
    raw = remote_event_bytes(item)
    accept_receipt(LocalReceiptSink(source), item["event_id"], raw)
    path = source / (item["event_id"] + ".json")
    if damage == "unknown":
        (source / "notes").write_text("unselected")
    elif damage == "partial":
        (source / ".receipt-interrupted").write_bytes(raw)
    elif damage == "noncanonical":
        path.write_text(json.dumps(item))
    else:
        path.rename(source / ("d" * 32 + ".json"))
    with pytest.raises(ValueError):
        capture(source, BINDING)


def test_both_ends_restore_lost_acknowledgement_without_second_receipt(tmp_path, monkeypatch):
    source = tmp_path / "outbox.json"
    first = update_outbox(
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
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = HTTPSReceiptSink("https://example.test/alerts", "synthetic-token-123456")
    key = b"b" * 32
    binding = receiver_binding(key, (sink.host, sink.port, sink.path))
    options = {"record_delivery_evidence": True, "delivery_binding_key": key}

    def interrupted(item):
        accept_receipt(LocalReceiptSink(receipts), item["event_id"], remote_event_bytes(item))
        raise TemporaryDeliveryError("Synthetic lost acknowledgement")

    monkeypatch.setattr(sink, "deliver", interrupted)
    assert relay_with_retry(source, sink, now=lambda: 1000, **options)["status"] == (
        "temporary_failure"
    )
    receiver_snapshot = tmp_path / "receiver.json"
    receiver_digest = publish(receipts, receiver_snapshot, binding)
    sender_snapshot = tmp_path / "sender.json"
    sender_digest = publish_checkpoint(source, sender_snapshot)

    new_receipts = tmp_path / "restored-receiver"
    restore_receiver(receiver_snapshot, receiver_digest, binding, new_receipts)
    new_sender = tmp_path / "restored-sender"
    restore(sender_snapshot, sender_digest, new_sender)
    outbox = new_sender / "outbox.json"
    authorize_resume(outbox, sender_digest, binding, confirm_custody=True, now=1001)
    receipt = new_receipts / (first["event_id"] + ".json")
    before = receipt.stat().st_ino

    def accepted(item):
        accept_receipt(LocalReceiptSink(new_receipts), item["event_id"], remote_event_bytes(item))

    monkeypatch.setattr(sink, "deliver", accepted)
    assert relay_with_retry(outbox, sink, now=lambda: 1004, **options)["status"] == "deferred"
    assert relay_with_retry(outbox, sink, now=lambda: 1005, **options)["delivered"] == 1
    assert receipt.stat().st_ino == before
    assert receipt.read_bytes() == remote_event_bytes(first)
    assert len(list(new_receipts.glob("*.json"))) == 1
    assert update_outbox(outbox) == []
    assert update_outbox(source) == [first]


def test_receiver_publish_rejects_replaced_destination_before_writing(tmp_path, monkeypatch):
    from scripts import receiver_checkpoint

    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir(mode=0o700)
    destination.mkdir(mode=0o700)
    original = receiver_checkpoint.capture

    def replace_destination(directory, binding):
        raw = original(directory, binding)
        destination.rename(tmp_path / "original-destination")
        destination.mkdir(mode=0o700)
        return raw

    monkeypatch.setattr(receiver_checkpoint, "capture", replace_destination)
    with pytest.raises(ValueError, match="directory identity changed"):
        publish(source, destination / "receiver.json", BINDING)
    assert not list(destination.iterdir())
    assert not list((tmp_path / "original-destination").iterdir())
