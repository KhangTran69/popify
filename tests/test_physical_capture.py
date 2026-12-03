import json
import subprocess
from pathlib import Path

import pytest

from scripts import physical_capture as capture


def fake_run(args, timeout):
    if args[0] == "pg_basebackup":
        base = Path(args[args.index("-D") + 1])
        base.mkdir(mode=0o700)
        (base / "backup_manifest").write_text(
            json.dumps(
                {"WAL-Ranges": [{"Timeline": 2, "Start-LSN": "0/1000000", "End-LSN": "0/2000000"}]}
            )
        )
    return ""


def test_capture_restarts_after_timeline_change_and_waits_for_primary(tmp_path, monkeypatch):
    observations = iter([("123", None), ("123", 1), ("123", 2), ("123", 2), ("123", 2)])
    monkeypatch.setattr(capture, "probe", lambda *args: next(observations))
    monkeypatch.setattr(capture, "run", fake_run)
    monkeypatch.setattr(capture, "control_identity", lambda *args: "123")
    monkeypatch.setattr(capture.time, "sleep", lambda _: None)
    destination = tmp_path / "base"
    result = capture.capture(destination, "123", user="postgres", database="commerceops")
    assert result == {"status": "captured", "attempts": 3, "timeline": 2}
    assert destination.exists() and not list(tmp_path.glob(".capture-incomplete-*"))
    with pytest.raises(ValueError, match="already exists"):
        capture.capture(destination, "123", user="postgres", database="commerceops")


def test_capture_never_retries_wrong_cluster_or_publishes_failed_backup(tmp_path, monkeypatch):
    destination = tmp_path / "base"
    monkeypatch.setattr(capture, "probe", lambda *args: ("wrong", 2))
    with pytest.raises(ValueError, match="identity"):
        capture.capture(destination, "123", user="postgres", database="commerceops")
    monkeypatch.setattr(capture, "probe", lambda *args: ("123", 2))

    def fail(args, timeout):
        fake_run(args, timeout)
        raise subprocess.CalledProcessError(1, args[0])

    monkeypatch.setattr(capture, "run", fail)
    monkeypatch.setattr(capture.time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match="retry bound"):
        capture.capture(destination, "123", user="postgres", database="commerceops", attempts=2)
    assert not destination.exists() and not list(tmp_path.glob(".capture-incomplete-*"))


def test_spanning_manifest_is_not_publishable(tmp_path):
    (tmp_path / "backup_manifest").write_text(
        json.dumps(
            {
                "WAL-Ranges": [
                    {"Timeline": 1, "Start-LSN": "0/1000000", "End-LSN": "0/2000000"},
                    {"Timeline": 2, "Start-LSN": "0/2000000", "End-LSN": "0/3000000"},
                ]
            }
        )
    )
    with pytest.raises(capture.RetryCapture, match="timeline boundary"):
        capture.manifest_timeline(tmp_path)
