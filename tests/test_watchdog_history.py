import json

import pytest

from scripts import watch_operations, watchdog_history


def window():
    return watchdog_history.schedule("synthetic", 1000, 1300, 60)


def test_missing_slots_and_worst_observed_status_are_distinct(tmp_path):
    path = tmp_path / "history.json"
    for now, status in (
        (1000, "healthy"),
        (1010, "unavailable"),
        (1020, "healthy"),
        (1120, "attention"),
        (1240, "healthy"),
    ):
        watchdog_history.record(path, window(), now, status)
    data = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    report = watchdog_history.summarize(data, 1250)
    assert report["completed_slots"] == 4
    assert report["unobserved_completed_slots"] == 2
    assert report["observed_completed_slots_by_worst_status"] == {
        "healthy": 0,
        "attention": 1,
        "unavailable": 1,
    }
    assert report["observations_in_open_slot"] == 1
    assert not report["window_complete"]
    complete = watchdog_history.summarize(data, 1300)
    assert complete["window_complete"] and complete["unobserved_completed_slots"] == 2
    assert complete["observed_completed_slots_by_worst_status"]["healthy"] == 1
    assert complete["gate_decision"] == "not_evaluated"


def test_replay_conflict_rollover_and_window_change_preserve_history(tmp_path):
    path = tmp_path / "history.json"
    watchdog_history.record(path, window(), 1000, "unavailable")
    before = path.read_bytes()
    watchdog_history.record(path, window(), 1000, "unavailable")
    for when, status in ((1000, "healthy"), (999, "healthy"), (1300, "healthy")):
        with pytest.raises(ValueError):
            watchdog_history.record(path, window(), when, status)
    with pytest.raises(ValueError, match="window changed"):
        watchdog_history.record(
            path, watchdog_history.schedule("synthetic", 1000, 1360, 60), 1001, "healthy"
        )
    assert path.read_bytes() == before


def test_history_corruption_and_capacity_fail_closed(tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    watchdog_history.record(path, window(), 1000, "healthy")
    monkeypatch.setattr(watchdog_history, "MAX_OBSERVATIONS", 5)
    for now in range(1001, 1005):
        watchdog_history.record(path, window(), now, "attention")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="full"):
        watchdog_history.record(path, window(), 1005, "healthy")
    assert path.read_bytes() == before
    path.write_text('{"version":1,"version":1}')
    with pytest.raises(ValueError):
        watchdog_history.record(path, window(), 1005, "healthy")


@pytest.mark.parametrize(
    "scope,start,end,interval",
    [
        ("unknown", 1000, 1300, 60),
        ("synthetic", True, 1300, 60),
        ("synthetic", 1000, 1301, 60),
        ("synthetic", 1000, 1000, 60),
        ("synthetic", 1000, 1300, 1),
    ],
)
def test_bad_observation_windows_refused(scope, start, end, interval):
    with pytest.raises(ValueError):
        watchdog_history.schedule(scope, start, end, interval)


def test_watchdog_records_real_unavailable_observation_without_raw_details(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "history.json"
    outbox = tmp_path / "missing-outbox.json"
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1000)
    args = [
        "--outbox-file",
        str(outbox),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--history-file",
        str(path),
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
    assert json.loads(path.read_text())["observations"] == [[1000, "unavailable"]]
    assert str(outbox) not in path.read_text()
    assert watchdog_history.main([str(path)]) == 0
    output = capsys.readouterr().out.splitlines()
    assert json.loads(output[-1])["observations_in_open_slot"] == 1


def test_bound_history_rejects_policy_changes_and_unbound_reports(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    tmp_path.chmod(0o700)
    path = tmp_path / "history.json"
    source = tmp_path / "outbox.json"
    policy = {"monitor_age": 60, "relay_age": 60, "receiver_binding": None}
    binding = watchdog_history.policy_binding(key, window(), source, policy)
    watchdog_history.record(path, window(), 1000, "healthy", binding=binding)
    before = path.read_bytes()
    changed = watchdog_history.policy_binding(key, window(), source, {**policy, "relay_age": 120})
    for other in (None, changed):
        with pytest.raises(ValueError, match="selected policy"):
            watchdog_history.record(path, window(), 1001, "healthy", binding=other)
        with pytest.raises(ValueError, match="selected policy"):
            watchdog_history.summarize(json.loads(before), 1060, expected_binding=other)
    assert path.read_bytes() == before
    report = watchdog_history.summarize(json.loads(before), 1060, expected_binding=binding)
    assert report["policy_binding_verified"]
    assert binding not in json.dumps(report)
    assert str(source) not in before.decode()
    assert (
        watchdog_history.policy_binding(key, window(), source.with_suffix(".other"), policy)
        != binding
    )


def test_bound_history_refuses_legacy_upgrade(tmp_path):
    path = tmp_path / "history.json"
    watchdog_history.record(path, window(), 1000, "healthy")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="selected policy"):
        watchdog_history.record(path, window(), 1001, "healthy", binding="a" * 64)
    assert path.read_bytes() == before


def test_policy_selection_cli_is_no_clobber_and_rejects_drift(tmp_path, monkeypatch, capsys):
    tmp_path.chmod(0o700)
    key = tmp_path / "history-key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    selected = tmp_path / "selected"
    path = tmp_path / "history.json"
    outbox = tmp_path / "missing-outbox.json"
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1000)
    args = [
        "--outbox-file",
        str(outbox),
        "--max-monitor-age-seconds",
        "60",
        "--max-relay-age-seconds",
        "60",
        "--max-pending-age-seconds",
        "60",
        "--history-file",
        str(path),
        "--history-scope",
        "synthetic",
        "--history-start-epoch",
        "1000",
        "--history-end-epoch",
        "1300",
        "--history-interval-seconds",
        "60",
        "--history-policy-key-file",
        str(key),
        "--expected-history-policy-file",
        str(selected),
    ]
    publish = args + ["--publish-history-policy", "--confirm-approved-history-policy"]
    assert watch_operations.main(publish) == 0
    original = selected.read_bytes()
    assert not path.exists() and not outbox.exists()
    assert watch_operations.main(publish) == 2
    assert selected.read_bytes() == original
    assert watch_operations.main(args) == 2
    before = path.read_bytes()
    assert json.loads(before)["observations"] == [[1000, "unavailable"]]
    changed = list(args)
    changed[changed.index("--max-relay-age-seconds") + 1] = "120"
    monkeypatch.setattr(watch_operations.time, "time", lambda: 1001)
    assert watch_operations.main(changed) == 2
    assert path.read_bytes() == before
    assert watchdog_history.main([str(path)]) == 2
    assert watchdog_history.main([str(path), "--expected-policy-file", str(selected)]) == 0
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["policy_binding_verified"] and report["gate_decision"] == "not_evaluated"
    assert original.decode().strip() not in json.dumps(report)


def test_summary_rejects_changed_window_with_unchanged_policy_token(tmp_path, monkeypatch, capsys):
    tmp_path.chmod(0o700)
    selected = tmp_path / "selection"
    history = tmp_path / "history"
    binding = "a" * 64
    watchdog_history.publish_policy(selected, binding, window())
    watchdog_history.record(history, window(), 1000, "healthy", binding=binding)
    monkeypatch.setattr(watchdog_history.time, "time", lambda: 1300)
    args = [str(history), "--expected-policy-file", str(selected)]
    assert watchdog_history.main(args) == 0
    assert json.loads(capsys.readouterr().out)["policy_window_verified"]
    data = json.loads(history.read_text())
    data["schedule"]["scope"] = "operator_supplied"
    history.write_text(json.dumps(data))
    before = history.read_bytes()
    assert watchdog_history.main(args) == 2
    assert json.loads(capsys.readouterr().out) == {"status": "unavailable"}
    assert history.read_bytes() == before


def test_legacy_opaque_selection_is_explicitly_window_unverified(tmp_path, monkeypatch, capsys):
    tmp_path.chmod(0o700)
    selected = tmp_path / "legacy-selection"
    selected.write_text("a" * 64 + "\n")
    selected.chmod(0o600)
    history = tmp_path / "history"
    watchdog_history.record(history, window(), 1000, "healthy", binding="a" * 64)
    monkeypatch.setattr(watchdog_history.time, "time", lambda: 1300)
    assert watchdog_history.main([str(history), "--expected-policy-file", str(selected)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["policy_binding_verified"] and not report["policy_window_verified"]
    assert report["gate_decision"] == "not_evaluated"
