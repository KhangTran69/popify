import json

import pytest

from scripts import check_operations as monitor
from scripts.relay_alerts import LocalReceiptSink, relay_with_retry
from scripts.watch_operations import inspect, main


def snapshot(*codes):
    return {
        "status": "attention" if codes else "healthy",
        "alerts": [
            {"code": code, "severity": "warning", "message": "Synthetic", "action": "Inspect"}
            for code in codes
        ],
    }


def check(path, now=1000):
    return inspect(path, max_monitor_age=60, max_relay_age=60, max_pending_age=90, now=now)


def test_missing_empty_and_stalled_scheduler_are_distinct(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    outbox = tmp_path / "outbox.json"
    assert check(outbox)["status"] == "unavailable"
    monitor.update_outbox(outbox, snapshot())
    monitor.record_heartbeat(outbox, "monitor", 0, now=1000)
    assert check(outbox)["relay"]["status"] == "unavailable"
    relay_with_retry(outbox, lambda event: None, now=lambda: 1000, record_completion=True)
    assert check(outbox)["status"] == "healthy"
    assert check(outbox, 1060)["status"] == "healthy"
    assert check(outbox, 1061)["monitor"]["status"] == "stale"
    assert check(outbox, 1061)["relay"]["status"] == "stale"


def test_real_monitor_and_relay_publish_completion(tmp_path, monkeypatch, capsys):
    outbox = tmp_path / "outbox.json"
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)

    def unavailable():
        raise RuntimeError("sensitive diagnostic")

    monkeypatch.setattr(monitor, "SessionLocal", unavailable)
    assert monitor.main(["--outbox-file", str(outbox), "--record-heartbeat"]) == 2
    assert check(outbox)["monitor"]["status"] == "failed"
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    result = relay_with_retry(
        outbox, LocalReceiptSink(receipts), now=lambda: 1000, record_completion=True
    )
    assert result["pending_count"] == 0
    assert check(outbox)["relay"]["status"] == "fresh"
    assert check(outbox)["status"] == "unavailable"
    assert "sensitive diagnostic" not in capsys.readouterr().out


def test_older_unacknowledged_events_escalate_even_with_fresh_schedulers(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor.time, "time", lambda: 900)
    outbox = tmp_path / "outbox.json"
    pending = monitor.update_outbox(outbox, snapshot("orders_overdue"))
    monitor.record_heartbeat(outbox, "monitor", 1, now=1000)
    monitor.record_heartbeat(outbox, "relay", 1, now=1000)
    report = check(outbox)
    assert report["status"] == "unavailable"
    assert report["handoff"]["status"] == "overdue"
    assert pending[0]["event_id"] not in json.dumps(report)
    assert monitor.update_outbox(outbox) == pending


def test_clock_rollback_future_and_corrupt_heartbeat_fail_closed(tmp_path):
    outbox = tmp_path / "outbox.json"
    monitor.update_outbox(outbox, snapshot())
    monitor.record_heartbeat(outbox, "monitor", 0, now=1001)
    assert check(outbox)["monitor"]["status"] == "unavailable"
    with pytest.raises(ValueError, match="rollback"):
        monitor.record_heartbeat(outbox, "monitor", 0, now=1000)
    path = tmp_path / "outbox.json.monitor.heartbeat.json"
    path.write_text('{"version":1,"version":1}')
    assert check(outbox, 1001)["monitor"]["status"] == "unavailable"
    assert path.stat().st_mode & 0o777 == 0o600


def test_manual_ack_and_listing_cannot_refresh_monitor(tmp_path, capsys):
    path = tmp_path / "outbox.json"
    for command in (["--list-pending"], ["--ack-event", "a" * 32]):
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--outbox-file", str(path), "--record-heartbeat", *command])
        assert exc.value.code == 2
    assert not (tmp_path / "outbox.json.monitor.heartbeat.json").exists()
    assert (
        main(
            [
                "--outbox-file",
                str(path),
                "--max-monitor-age-seconds",
                "60",
                "--max-relay-age-seconds",
                "60",
                "--max-pending-age-seconds",
                "90",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"


def test_delivery_observation_distinguishes_idle_local_and_https(tmp_path, monkeypatch):
    from scripts.delivery_evidence import evidence_path

    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    path = tmp_path / "outbox.json"
    monitor.update_outbox(path, snapshot())
    monitor.record_heartbeat(path, "monitor", 0, now=1000)
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    sink = LocalReceiptSink(receipts)
    relay_with_retry(
        path, sink, now=lambda: 1000, record_completion=True, record_delivery_evidence=True
    )

    def required(kind, now=1000):
        return inspect(
            path,
            max_monitor_age=60,
            max_relay_age=60,
            max_pending_age=90,
            required_delivery_kind=kind,
            max_delivery_age=60,
            now=now,
        )

    assert check(path)["status"] == "healthy"
    assert required("local")["delivery_evidence"]["status"] == "unobserved"
    assert required("local")["status"] == "unavailable"
    monitor.update_outbox(path, snapshot("orders_overdue"))
    relay_with_retry(
        path, sink, now=lambda: 1000, record_completion=True, record_delivery_evidence=True
    )
    assert required("local")["delivery_evidence"]["status"] == "observed"
    assert required("https")["delivery_evidence"]["status"] == "unobserved"
    before = evidence_path(path).read_bytes()
    relay_with_retry(
        path, sink, now=lambda: 1061, record_completion=True, record_delivery_evidence=True
    )
    assert evidence_path(path).read_bytes() == before
    assert required("local", 1061)["delivery_evidence"]["status"] == "stale"
    assert evidence_path(path).stat().st_mode & 0o777 == 0o600


def test_failed_delivery_evidence_publication_keeps_head(tmp_path, monkeypatch):
    from scripts import relay_alerts
    from scripts.delivery_evidence import evidence_path

    path = tmp_path / "outbox.json"
    events = monitor.update_outbox(path, snapshot("orders_overdue"))
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)

    def unavailable(*args):
        raise OSError("private state diagnostic")

    monkeypatch.setattr(relay_alerts, "record_delivery", unavailable)
    with pytest.raises(OSError):
        relay_with_retry(
            path,
            LocalReceiptSink(receipts),
            now=lambda: 1000,
            record_delivery_evidence=True,
        )
    assert monitor.update_outbox(path) == events
    assert not evidence_path(path).exists()
    assert len(list(receipts.glob("*.json"))) == 1


def test_watchdog_requires_matching_private_receiver_binding(tmp_path, monkeypatch, capsys):
    from scripts import delivery_evidence

    path = tmp_path / "outbox.json"
    url_file = tmp_path / "approved-url"
    key_file = tmp_path / "binding-key"
    key = b"b" * 32
    url = "https://receiver.example.test/alerts"
    url_file.write_text(url + "\n")
    key_file.write_bytes(key)
    for private in (url_file, key_file):
        private.chmod(0o600)
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    monitor.update_outbox(path, snapshot())
    monitor.record_heartbeat(path, "monitor", 0, now=1000)
    monitor.record_heartbeat(path, "relay", 0, now=1000)
    delivery_evidence.record(path, "https", 1000)
    args = [
        "--outbox-file",
        str(path),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "90",
        "--required-delivery-kind",
        "https",
        "--max-delivery-age-seconds",
        "60",
        "--expected-delivery-url-file",
        str(url_file),
        "--delivery-binding-key-file",
        str(key_file),
    ]
    assert main(args) == 2
    binding = delivery_evidence.receiver_binding(key, delivery_evidence.https_endpoint(url))
    delivery_evidence.enforce_selection(path, binding, initialize=True)
    delivery_evidence.record(path, "https", 1000, binding=binding)
    assert main(args) == 0
    url_file.write_text(url + "-changed")
    assert main(args) == 2
    key_file.chmod(0o644)
    assert main(args) == 2
    output = capsys.readouterr().out
    assert url not in output and binding not in output


@pytest.mark.parametrize("reason", ["temporary", "blocked", "in_flight"])
def test_watchdog_detects_durable_failure_before_next_heartbeat(tmp_path, monkeypatch, reason):
    from scripts.relay_alerts import BlockedDeliveryError, TemporaryDeliveryError

    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    path = tmp_path / "outbox.json"
    events = monitor.update_outbox(path, snapshot("orders_overdue", "support_overdue"))
    monitor.record_heartbeat(path, "monitor", 1, now=1000)
    monitor.record_heartbeat(path, "relay", 0, now=1000)

    def interrupted(_event):
        if reason == "in_flight":
            raise RuntimeError("synthetic interrupted delivery")
        if reason == "blocked":
            raise BlockedDeliveryError("synthetic conflict")
        raise TemporaryDeliveryError("synthetic outage")

    if reason == "in_flight":
        with pytest.raises(RuntimeError):
            relay_with_retry(path, interrupted, now=lambda: 1000)
    else:
        relay_with_retry(path, interrupted, now=lambda: 1000)
    report = check(path)
    assert report["relay"]["status"] == "fresh"
    expected = "interrupted" if reason == "in_flight" else reason
    assert report["relay_retry"] == {"status": expected, "attempts": 1}
    assert report["status"] == "unavailable"
    if reason == "in_flight":
        relay_lock = path.with_name(path.name + ".relay.lock")
        with monitor.exclusive_file_lock(relay_lock, wait_seconds=0):
            active = check(path)
            assert active["relay_retry"] == {"status": "in_flight", "attempts": 1}
            assert active["status"] == "attention"
    assert events[0]["event_id"] not in json.dumps(report)
    monitor.update_outbox(path, acknowledge=events[0]["event_id"])
    assert check(path)["relay_retry"] == {"status": "clear", "attempts": 0}
    assert check(path)["status"] == "attention"
    assert monitor.update_outbox(path) == events[1:]


def test_watchdog_rejects_corrupt_retry_even_without_pending_work(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    path = tmp_path / "outbox.json"
    monitor.update_outbox(path, snapshot())
    monitor.record_heartbeat(path, "monitor", 0, now=1000)
    monitor.record_heartbeat(path, "relay", 0, now=1000)
    retry = path.with_name(path.name + ".retry.json")
    retry.write_text('{"version":true}')
    retry.chmod(0o600)
    before = retry.read_bytes()
    report = check(path)
    assert report["status"] == "unavailable"
    assert report["relay_retry"] == {"status": "unavailable", "attempts": None}
    assert retry.read_bytes() == before


def test_watchdog_refuses_changed_event_after_interrupted_relay(tmp_path, monkeypatch):
    from scripts.relay_alerts import TemporaryDeliveryError

    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    path = tmp_path / "outbox.json"
    events = monitor.update_outbox(path, snapshot("orders_overdue"))
    monitor.record_heartbeat(path, "monitor", 1, now=1000)
    monitor.record_heartbeat(path, "relay", 0, now=1000)

    def unavailable(_event):
        raise TemporaryDeliveryError("synthetic")

    relay_with_retry(path, unavailable, now=lambda: 1000)
    with monitor.locked_state(path) as (target, data):
        data["pending"][0]["message"] = "Changed after failed delivery"
        monitor.atomic_write(target, data)
    report = check(path)
    assert report["status"] == "unavailable"
    assert report["relay_retry"] == {"status": "unavailable", "attempts": None}
    assert events[0]["event_id"] not in json.dumps(report)
    assert "Changed after failed delivery" not in json.dumps(report)


def test_watchdog_refuses_wrong_or_missing_selected_receiver(tmp_path, monkeypatch):
    from scripts import delivery_evidence

    path = tmp_path / "outbox.json"
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    monitor.update_outbox(path, snapshot())
    monitor.record_heartbeat(path, "monitor", 0, now=1000)
    monitor.record_heartbeat(path, "relay", 0, now=1000)
    binding = "a" * 64
    delivery_evidence.enforce_selection(path, binding, initialize=True)
    delivery_evidence.record(path, "https", 1000, binding=binding)
    assert check(path)["status"] == "unavailable"
    for other in ("b" * 64, binding):
        result = inspect(
            path,
            max_monitor_age=60,
            max_relay_age=60,
            max_pending_age=90,
            now=1000,
            required_delivery_kind="https",
            max_delivery_age=60,
            delivery_binding=other,
        )
        assert result["receiver_selection"] == ("matched" if other == binding else "unavailable")
        assert result["status"] == ("healthy" if other == binding else "unavailable")
    with pytest.raises(ValueError, match="bound receipt"):
        delivery_evidence.record(path, "local", 1001)
    assert (
        delivery_evidence.inspect(path, "https", 1001, 60, expected_binding=binding)["status"]
        == "observed"
    )


def test_missing_receiver_selection_blocks_observation_and_automatic_repair(tmp_path):
    from scripts import delivery_evidence

    path = tmp_path / "outbox.json"
    binding = "a" * 64
    delivery_evidence.enforce_selection(path, binding, initialize=True)
    delivery_evidence.record(path, "https", 1000, binding=binding)
    selection = delivery_evidence.selection_path(path)
    selection.unlink()
    assert delivery_evidence.selected_receiver_status(path, binding) == "unavailable"
    assert delivery_evidence.selected_receiver_status(path, None) == "unavailable"
    assert (
        delivery_evidence.inspect(path, "https", 1001, 60, expected_binding=binding)["status"]
        == "unobserved"
    )
    with pytest.raises(ValueError, match="without durable receiver selection"):
        delivery_evidence.enforce_selection(path, binding, initialize=True)
    assert not selection.exists()


def test_independent_escalation_preserves_incident_until_healthy(tmp_path, monkeypatch):
    from scripts.relay_alerts import remote_event_bytes
    from scripts.watch_operations import ESCALATION_CODE, publish_escalation

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    monkeypatch.setattr(monitor.time, "time", lambda: 1000)
    monitor.update_outbox(primary, snapshot("orders_overdue"))
    original = primary.read_bytes()
    publish_escalation(primary, escalation, {"status": "unavailable"})
    opened = monitor.update_outbox(escalation)
    assert len(opened) == 1 and opened[0]["code"] == ESCALATION_CODE
    assert json.loads(remote_event_bytes(opened[0]))["severity"] == "critical"
    publish_escalation(primary, escalation, {"status": "attention"})
    assert monitor.update_outbox(escalation) == opened
    publish_escalation(primary, escalation, {"status": "healthy"})
    pending = monitor.update_outbox(escalation)
    assert [event["transition"] for event in pending] == ["opened", "resolved"]
    assert primary.read_bytes() == original
    with pytest.raises(ValueError, match="separate private directory"):
        publish_escalation(primary, primary, {"status": "unavailable"})
    with pytest.raises(ValueError, match="alias selected evidence"):
        publish_escalation(primary, escalation, {"status": "unavailable"}, protected=[escalation])


def test_escalation_cannot_resolve_an_unrelated_outbox_or_alias_its_lock(tmp_path):
    from scripts.watch_operations import publish_escalation

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    monitor.update_outbox(escalation, snapshot("orders_overdue"))
    before = escalation.read_bytes()
    with pytest.raises(ValueError, match="unrelated alert codes"):
        publish_escalation(primary, escalation, {"status": "healthy"})
    assert escalation.read_bytes() == before
    with pytest.raises(ValueError, match="alias selected evidence"):
        publish_escalation(
            primary,
            escalation,
            {"status": "unavailable"},
            protected=[escalation.with_name(escalation.name + ".lock")],
        )
    assert escalation.read_bytes() == before


def test_watchdog_history_failure_cannot_resolve_durable_escalation(tmp_path, monkeypatch):
    from scripts import watch_operations

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    history = tmp_path / "history.json"
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1000)
    watch_operations.publish_escalation(primary, escalation, {"status": "unavailable"})
    opened = monitor.update_outbox(escalation)
    monkeypatch.setattr(watch_operations, "inspect", lambda *_args, **_kw: {"status": "healthy"})
    history.write_text('{"version":1,"version":1}')
    history.chmod(0o600)
    before = history.read_bytes()
    args = [
        "--outbox-file",
        str(primary),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--escalation-outbox-file",
        str(escalation),
        "--history-file",
        str(history),
        "--history-scope",
        "synthetic",
        "--history-start-epoch",
        "1000",
        "--history-end-epoch",
        "1300",
        "--history-interval-seconds",
        "60",
    ]
    assert watch_operations.main(args) == 2
    assert monitor.update_outbox(escalation) == opened
    assert history.read_bytes() == before
    history.unlink()
    assert watch_operations.main(args) == 0
    assert [event["transition"] for event in monitor.update_outbox(escalation)] == [
        "opened",
        "resolved",
    ]


def test_watchdog_binding_failure_publishes_separate_durable_incident(tmp_path):
    from scripts import watch_operations

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    monitor.update_outbox(primary, snapshot("orders_overdue"))
    before = primary.read_bytes()
    args = [
        "--outbox-file",
        str(primary),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--required-delivery-kind",
        "https",
        "--max-delivery-age-seconds",
        "60",
        "--expected-delivery-url-file",
        str(tmp_path / "missing-url"),
        "--delivery-binding-key-file",
        str(tmp_path / "missing-key"),
        "--escalation-outbox-file",
        str(escalation),
    ]
    assert watch_operations.main(args) == 2
    pending = monitor.update_outbox(escalation)
    assert len(pending) == 1 and pending[0]["code"] == watch_operations.ESCALATION_CODE
    assert primary.read_bytes() == before
    assert watch_operations.main(args) == 2
    assert monitor.update_outbox(escalation) == pending


@pytest.mark.parametrize("suffix", ["", ".lock", ".retry.json", ".watchdog.lock"])
def test_watchdog_rejects_history_alias_before_writing(tmp_path, monkeypatch, suffix):
    from scripts import watch_operations

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    history = escalation.with_name(escalation.name + suffix)
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1000)
    monkeypatch.setattr(watch_operations, "inspect", lambda *_args, **_kw: {"status": "healthy"})
    args = [
        "--outbox-file",
        str(primary),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--escalation-outbox-file",
        str(escalation),
        "--history-file",
        str(history),
        "--history-scope",
        "synthetic",
        "--history-start-epoch",
        "1000",
        "--history-end-epoch",
        "1300",
        "--history-interval-seconds",
        "60",
    ]
    assert watch_operations.main(args) == 2
    assert not list(escalation_dir.iterdir())
    assert not list(primary_dir.iterdir())


def test_watchdog_serializes_observation_through_escalation(tmp_path, monkeypatch):
    from scripts import watch_operations

    primary_dir, escalation_dir = tmp_path / "primary", tmp_path / "escalation"
    primary_dir.mkdir(mode=0o700)
    escalation_dir.mkdir(mode=0o700)
    primary, escalation = primary_dir / "outbox.json", escalation_dir / "outbox.json"
    lock = escalation.with_name(escalation.name + ".watchdog.lock")
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1000)
    args = [
        "--outbox-file",
        str(primary),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--escalation-outbox-file",
        str(escalation),
    ]
    watch_operations.publish_escalation(primary, escalation, {"status": "unavailable"})
    opened = escalation.read_bytes()

    def healthy(*_args, **_kwargs):
        with (
            pytest.raises(monitor.MonitorLockBusy),
            monitor.exclusive_file_lock(lock, wait_seconds=0),
        ):
            pytest.fail("Observation ran without owning the watchdog lock")
        return {"status": "healthy"}

    monkeypatch.setattr(watch_operations, "inspect", healthy)
    with monitor.exclusive_file_lock(lock, wait_seconds=0):
        assert watch_operations.main(args) == 2
        assert escalation.read_bytes() == opened

    publish = watch_operations.publish_escalation

    def checked_publish(*args, **kwargs):
        with (
            pytest.raises(monitor.MonitorLockBusy),
            monitor.exclusive_file_lock(lock, wait_seconds=0),
        ):
            pytest.fail("Publication ran without owning the watchdog lock")
        return publish(*args, **kwargs)

    monkeypatch.setattr(watch_operations, "publish_escalation", checked_publish)
    assert watch_operations.main(args) == 0
    assert [event["transition"] for event in monitor.update_outbox(escalation)] == [
        "opened",
        "resolved",
    ]
