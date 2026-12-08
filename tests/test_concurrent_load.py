import subprocess

from scripts.concurrent_load import (
    _commit,
    _replay_matches,
    latency_summary,
    load_failures,
    status_summary,
)


def test_latency_summary_reports_nearest_rank_tail_percentiles():
    assert latency_summary([1, 2, 3, 4, 100]) == {
        "count": 5,
        "p50_ms": 3.0,
        "p95_ms": 100.0,
        "p99_ms": 100.0,
        "mean_ms": 22.0,
        "max_ms": 100.0,
    }


def test_status_summary_is_deterministic():
    assert status_summary([200, 202, 202, 500]) == {
        "200": 1,
        "202": 2,
        "500": 1,
    }


def test_load_failures_reject_errors_slow_acknowledgments_and_incomplete_results():
    report = {
        "rounds": [
            {
                "configured_events": 10,
                "processed": 9,
                "intake_statuses": {"202": 10},
                "worker_statuses": {"processed": 9, "failed": 1},
                "intake_latency": {"p95_ms": 700},
                "queue_wait": {"count": 8, "p95_ms": 130000},
                "drain_seconds": 12,
            }
        ]
    }
    failures = load_failures(report)
    assert "round 1: processed 9/10 deliveries" in failures
    assert "round 1: queue-wait samples 8/9 processed deliveries" in failures
    assert "round 1: intake p95 700.0 ms exceeds 500 ms" in failures
    assert "round 1: queue p95 130000.0 ms exceeds 120000 ms" in failures
    assert "round 1: unexpected worker statuses {'failed': 1}" in failures


def test_load_failures_accept_complete_deterministic_round():
    report = {
        "rounds": [
            {
                "configured_events": 10,
                "processed": 10,
                "intake_statuses": {"202": 10},
                "worker_statuses": {"processed": 10},
                "intake_latency": {"p95_ms": 50},
                "queue_wait": {"count": 10, "p95_ms": 1000},
                "drain_seconds": 2,
            }
        ]
    }
    assert load_failures(report) == []


def test_load_failures_reports_unavailable_latency_instead_of_crashing():
    report = {
        "rounds": [
            {
                "configured_events": 1,
                "processed": 0,
                "intake_statuses": {},
                "worker_statuses": {},
                "intake_latency": {"p95_ms": None},
                "queue_wait": {"count": 0, "p95_ms": None},
                "drain_seconds": 1,
            }
        ]
    }
    assert load_failures(report) == [
        "round 1: processed 0/1 deliveries",
        "round 1: intake p95 unavailable",
        "round 1: queue p95 unavailable",
    ]


def test_replay_must_return_the_original_integer_delivery_id():
    assert _replay_matches(200, {"duplicate": True, "delivery_id": 41}, 41)
    assert not _replay_matches(200, {"duplicate": True, "delivery_id": 42}, 41)
    assert not _replay_matches(200, {"duplicate": True, "delivery_id": True}, 1)
    assert not _replay_matches(200, {"duplicate": True}, 41)


def test_configured_commit_still_marks_uncommitted_or_untracked_work(monkeypatch):
    monkeypatch.setenv("POPIFY_LOAD_TEST_COMMIT", "0123456")

    def fake_run(command, **kwargs):
        assert kwargs["capture_output"] is True
        if command[1] == "rev-parse":
            return subprocess.CompletedProcess(command, 0, "89abcde\n", "")
        assert command[1:] == ["status", "--porcelain", "--untracked-files=all"]
        return subprocess.CompletedProcess(command, 0, "?? untracked.py\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _commit() == "0123456 + working tree changes"


def test_configured_commit_does_not_require_git_inside_runtime_image(monkeypatch):
    monkeypatch.setenv("POPIFY_LOAD_TEST_COMMIT", "0123456")

    def fake_run(command, **kwargs):
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert _commit() == "0123456"
