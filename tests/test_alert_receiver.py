import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from scripts.alert_receiver import ReceiptRejected, accept_receipt, make_app
from scripts.relay_alerts import LocalReceiptSink, remote_event_bytes

TOKEN = "synthetic-receiver-token-123"


def synthetic_event():
    return {
        "event_id": "a" * 32,
        "code": "orders_overdue",
        "severity": "warning",
        "transition": "opened",
        "observed_at_epoch": 1000,
    }


def test_receiver_restart_and_concurrent_replay_preserve_one_receipt(tmp_path):
    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    event = synthetic_event()
    raw = remote_event_bytes(event)
    key = event["event_id"]

    def receive(_):
        return accept_receipt(LocalReceiptSink(directory), key, raw)

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(receive, range(8)))
    expected = {"event_id": key, "sha256": hashlib.sha256(raw).hexdigest()}
    assert replies == [expected] * 8
    destination = directory / (key + ".json")
    before = destination.stat()
    assert destination.read_bytes() == raw
    assert receive(None) == expected
    assert destination.stat().st_ino == before.st_ino
    changed = remote_event_bytes({**event, "transition": "resolved"})
    with pytest.raises(ReceiptRejected) as exc:
        accept_receipt(LocalReceiptSink(directory), key, changed)
    assert exc.value.status == 409
    assert destination.read_bytes() == raw
    assert list(directory.glob("*.json")) == [destination]


def test_receiver_http_authentication_framing_and_privacy(tmp_path):
    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    event = synthetic_event()
    key = event["event_id"]
    raw = remote_event_bytes(event)
    headers = {
        "Authorization": "Bearer " + TOKEN,
        "Idempotency-Key": key,
        "Content-Type": "application/json",
    }
    with TestClient(make_app(directory, TOKEN), follow_redirects=False) as client:
        assert client.post("/alerts", content=raw).status_code == 401
        assert (
            client.post(
                "/alerts", content=raw, headers={**headers, "Authorization": "bad"}
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/alerts", content=raw, headers={**headers, "Idempotency-Key": "b" * 32}
            ).status_code
            == 400
        )
        for data in (
            json.dumps({**event, "message": "private synthetic data"}).encode(),
            json.dumps(event).encode(),
            raw.replace(b'"warning"', b'"critical"'),
            b"x" * 4097,
        ):
            assert client.post("/alerts", content=data, headers=headers).status_code == 400
        assert client.post("/alerts?private=1", content=raw, headers=headers).status_code == 400
        assert client.post("/alerts/", content=raw, headers=headers).status_code == 404
        assert not list(directory.iterdir())
        response = client.post("/alerts", content=raw, headers=headers)
        assert response.status_code == 201
        assert response.json() == {"event_id": key, "sha256": hashlib.sha256(raw).hexdigest()}
        assert client.post("/alerts", content=raw, headers=headers).json() == response.json()
        assert len(list(directory.glob("*.json"))) == 1


def test_receiver_storage_failure_is_retryable():
    event = synthetic_event()

    def failed(_):
        raise OSError("private storage path")

    with pytest.raises(ReceiptRejected) as exc:
        accept_receipt(failed, event["event_id"], remote_event_bytes(event))
    assert exc.value.status == 503
    assert "private storage path" not in str(exc.value)


def test_receiver_storage_replacement_never_acknowledges_other_directory(tmp_path, monkeypatch):
    import os

    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    original = tmp_path / "original"
    sink = LocalReceiptSink(directory)
    item = synthetic_event()
    raw = remote_event_bytes(item)
    real_link = os.link

    def replace_after_link(*args, **kwargs):
        real_link(*args, **kwargs)
        directory.rename(original)
        directory.mkdir(mode=0o700)

    monkeypatch.setattr(os, "link", replace_after_link)
    with pytest.raises(ReceiptRejected) as exc:
        accept_receipt(sink, item["event_id"], raw)
    assert exc.value.status == 503
    assert not list(directory.glob("*.json"))
    receipt = original / (item["event_id"] + ".json")
    assert receipt.read_bytes() == raw
    monkeypatch.setattr(os, "link", real_link)
    with pytest.raises(ReceiptRejected) as exc:
        accept_receipt(sink, item["event_id"], raw)
    assert exc.value.status == 503
    (directory / ".receiver.lock").unlink()
    directory.rmdir()
    original.rename(directory)
    reply = accept_receipt(sink, item["event_id"], raw)
    assert reply["sha256"] == hashlib.sha256(raw).hexdigest()
    assert len(list(directory.glob("*.json"))) == 1


def test_receiver_fsync_failure_replays_same_durable_identity(tmp_path, monkeypatch):
    import os
    import stat

    directory = tmp_path / "receipts"
    directory.mkdir(mode=0o700)
    sink = LocalReceiptSink(directory)
    item = synthetic_event()
    raw = remote_event_bytes(item)
    real_fsync = os.fsync

    def interrupted(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("Synthetic storage failure after publication")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", interrupted)
    with pytest.raises(ReceiptRejected) as exc:
        accept_receipt(sink, item["event_id"], raw)
    assert exc.value.status == 503
    receipt = directory / (item["event_id"] + ".json")
    identity = receipt.stat().st_ino
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert accept_receipt(sink, item["event_id"], raw)["sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt.stat().st_ino == identity and receipt.read_bytes() == raw
