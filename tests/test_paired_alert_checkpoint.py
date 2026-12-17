import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from scripts import alert_checkpoint, paired_alert_checkpoint, receiver_checkpoint
from scripts.alert_receiver import accept_receipt
from scripts.check_operations import MonitorLockBusy, exclusive_file_lock, update_outbox
from scripts.delivery_evidence import receiver_binding
from scripts.relay_alerts import (
    HTTPSReceiptSink,
    LocalReceiptSink,
    TemporaryDeliveryError,
    relay_with_retry,
    remote_event_bytes,
)


@pytest.fixture
def interrupted_pair(tmp_path, monkeypatch):
    sender, receiver = tmp_path / "sender", tmp_path / "receiver"
    sender.mkdir(mode=0o700)
    receiver.mkdir(mode=0o700)
    outbox = sender / "outbox.json"
    event = update_outbox(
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
    sink = HTTPSReceiptSink("https://example.test/alerts", "synthetic-token-123456")
    key = b"b" * 32
    binding = receiver_binding(key, (sink.host, sink.port, sink.path))
    options = {"record_delivery_evidence": True, "delivery_binding_key": key}

    def interrupted(item):
        accept_receipt(LocalReceiptSink(receiver), item["event_id"], remote_event_bytes(item))
        raise TemporaryDeliveryError("Synthetic lost acknowledgement")

    monkeypatch.setattr(sink, "deliver", interrupted)
    assert relay_with_retry(outbox, sink, now=lambda: 1000, **options)["status"] == (
        "temporary_failure"
    )
    return outbox, receiver, binding, sink, options, event


def test_coordinated_capture_holds_sender_locks(interrupted_pair, monkeypatch):
    outbox, receiver, binding, *_ = interrupted_pair
    original = receiver_checkpoint.capture

    def verify_locks(directory, selected):
        for suffix in (".relay.lock", ".lock"):
            with (
                pytest.raises(MonitorLockBusy),
                exclusive_file_lock(outbox.with_name(outbox.name + suffix), wait_seconds=0),
            ):
                pytest.fail("Sender capture released its lock too early")
        return original(directory, selected)

    monkeypatch.setattr(receiver_checkpoint, "capture", verify_locks)
    paired_alert_checkpoint.capture(outbox, receiver, binding)
    with exclusive_file_lock(outbox.with_name(outbox.name + ".relay.lock"), wait_seconds=0):
        pass


def test_pair_restore_preserves_hold_retry_and_concurrent_replay(
    tmp_path, interrupted_pair, monkeypatch
):
    outbox, receiver, binding, sink, options, event = interrupted_pair
    snapshot = tmp_path / "pair.json"
    digest = paired_alert_checkpoint.publish(outbox, receiver, snapshot, binding)
    with pytest.raises(FileExistsError):
        paired_alert_checkpoint.publish(outbox, receiver, snapshot, binding)
    target = tmp_path / "restored"
    with pytest.raises(ValueError, match="digest mismatch"):
        paired_alert_checkpoint.restore(snapshot, "0" * 64, binding, target)
    assert not target.exists()
    result = paired_alert_checkpoint.restore(snapshot, digest, binding, target)
    restored = target / "sender" / "outbox.json"
    receipt = target / "receiver" / (event["event_id"] + ".json")
    identity = receipt.stat().st_ino
    assert result["relay_held"] and not result["external_acceptance"]
    with pytest.raises(ValueError, match="release of restored custody hold"):
        alert_checkpoint.capture(restored)
    with pytest.raises(ValueError, match="release of restored custody hold"):
        paired_alert_checkpoint.capture(restored, target / "receiver", binding)
    blocked_snapshot = tmp_path / "held-pair.json"
    with pytest.raises(ValueError, match="release of restored custody hold"):
        paired_alert_checkpoint.publish(restored, target / "receiver", blocked_snapshot, binding)
    assert not blocked_snapshot.exists()
    with pytest.raises(ValueError, match="custody authorization"):
        relay_with_retry(restored, sink, now=lambda: 1005, **options)
    with pytest.raises(ValueError, match="coordinated custody authorization"):
        alert_checkpoint.authorize_resume(
            restored, result["sender_sha256"], binding, confirm_custody=True, now=1001
        )
    paired_alert_checkpoint.authorize_resume(
        snapshot, digest, binding, target, confirm_custody=True, now=1001
    )
    recaptured = json.loads(
        paired_alert_checkpoint.capture(restored, target / "receiver", binding)
    )
    assert recaptured["sender"]["retry"] == json.loads(snapshot.read_bytes())["sender"]["retry"]
    receiver_sink = LocalReceiptSink(target / "receiver")

    def accepted(item):
        raw = remote_event_bytes(item)
        with ThreadPoolExecutor(max_workers=4) as pool:

            def replay(_index):
                return accept_receipt(receiver_sink, item["event_id"], raw)

            receipts = list(pool.map(replay, range(8)))
        assert all(value == receipts[0] for value in receipts)

    monkeypatch.setattr(sink, "deliver", accepted)
    assert relay_with_retry(restored, sink, now=lambda: 1004, **options)["status"] == "deferred"
    assert relay_with_retry(restored, sink, now=lambda: 1005, **options)["delivered"] == 1
    assert receipt.stat().st_ino == identity
    assert receipt.read_bytes() == remote_event_bytes(event)
    assert list((target / "receiver").glob("*.json")) == [receipt]
    assert update_outbox(restored) == []
    assert update_outbox(outbox) == [event]
    with pytest.raises(ValueError, match="destination must be absent"):
        paired_alert_checkpoint.restore(snapshot, digest, binding, target)


def test_pair_refuses_conflicting_receipt_and_partial_restore(
    tmp_path, interrupted_pair, monkeypatch
):
    outbox, receiver, binding, *_ = interrupted_pair
    raw = paired_alert_checkpoint.capture(outbox, receiver, binding)
    value = json.loads(raw)
    value["receiver"]["receipts"][0]["observed_at_epoch"] += 1
    with pytest.raises(ValueError, match="Conflicting"):
        paired_alert_checkpoint.validate_pair(value, binding)
    snapshot = tmp_path / "pair.json"
    digest = paired_alert_checkpoint.publish(outbox, receiver, snapshot, binding)

    def fail_restore(*_args):
        raise OSError("Synthetic receiver restore failure")

    monkeypatch.setattr(receiver_checkpoint, "restore", fail_restore)
    target = tmp_path / "restored"
    with pytest.raises(OSError, match="Synthetic"):
        paired_alert_checkpoint.restore(snapshot, digest, binding, target)
    assert not target.exists()


def test_acknowledged_retry_requires_bound_delivery_state(interrupted_pair, monkeypatch):
    from scripts import relay_alerts

    outbox, receiver, binding, sink, options, event = interrupted_pair

    def accepted(item):
        accept_receipt(LocalReceiptSink(receiver), item["event_id"], remote_event_bytes(item))

    monkeypatch.setattr(sink, "deliver", accepted)
    original = relay_alerts.write_retry

    def interrupt_cleanup(path, value):
        if value == {"version": 1}:
            raise OSError("Synthetic interruption after sender acknowledgement")
        original(path, value)

    monkeypatch.setattr(relay_alerts, "write_retry", interrupt_cleanup)
    with pytest.raises(OSError, match="Synthetic interruption"):
        relay_with_retry(outbox, sink, now=lambda: 1005, **options)
    assert update_outbox(outbox) == []
    value = json.loads(paired_alert_checkpoint.capture(outbox, receiver, binding))
    assert value["sender"]["retry"]["event_id"] == event["event_id"]
    assert value["sender"]["retry"]["reason"] == "in_flight"
    assert value["sender"]["delivery"]["version"] == 2
    delivery = value["sender"]["delivery"]
    value["sender"]["delivery"] = None
    with pytest.raises(ValueError, match="lacks matching delivery state"):
        paired_alert_checkpoint.validate_pair(value, binding)
    value["sender"]["delivery"] = delivery
    value["sender"]["retry"]["reason"] = "temporary"
    with pytest.raises(ValueError, match="lacks matching delivery state"):
        paired_alert_checkpoint.validate_pair(value, binding)


@pytest.mark.parametrize("damage", ["sender", "receiver"])
def test_paired_resume_refuses_changed_component(tmp_path, interrupted_pair, damage):
    outbox, receiver, binding, sink, options, event = interrupted_pair
    snapshot = tmp_path / "pair.json"
    digest = paired_alert_checkpoint.publish(outbox, receiver, snapshot, binding)
    target = tmp_path / "restored"
    paired_alert_checkpoint.restore(snapshot, digest, binding, target)
    restored = target / "sender" / "outbox.json"
    if damage == "sender":
        update_outbox(restored, acknowledge=event["event_id"])
    else:
        (target / "receiver" / (event["event_id"] + ".json")).unlink()
    with pytest.raises(ValueError, match="differs from the selected pair"):
        paired_alert_checkpoint.authorize_resume(
            snapshot, digest, binding, target, confirm_custody=True, now=1001
        )
    with pytest.raises(ValueError, match="custody authorization"):
        relay_with_retry(restored, sink, now=lambda: 1005, **options)
