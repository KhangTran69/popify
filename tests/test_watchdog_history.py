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
