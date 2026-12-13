import json
import subprocess
import sys

from scripts.collect_webhook_timing import LABELS, collect, expected_receipts


def receipt(duration, phases):
    return {
        "event": "http_request",
        "method": "POST",
        "route": "/webhooks/shopify/orders",
        "status": 202,
        "duration_ms": duration,
        "webhook_phases_ms": phases,
        "correlation_id": "private-id",
        "payload": "private-payload",
    }


def test_retains_first_and_slowest_without_private_fields():
    phases = dict.fromkeys(LABELS, 1.0)
    slow = {**phases, "database_commit": 4200.0}
    wrapped = {
        "event": "log_record",
        "logger": "commerceops",
        "message": json.dumps(receipt(4200 + len(LABELS) - 1, slow)),
    }
    report = collect(
        ["unrelated log", json.dumps(receipt(len(LABELS), phases)), json.dumps(wrapped)]
    )
    assert report["receipt_count"] == 2
    assert report["invalid_count"] == 0
    assert report["first"]["duration_ms"] == len(LABELS)
    assert report["slowest"]["phases_ms"]["audit_and_commit"] == 4200
    assert report["slowest"]["ordinal"] == 2
    assert report["phase_maxima"]["database_commit"] == {"ordinal": 2, "duration_ms": 4200}
    assert "private-" not in json.dumps(report)


def test_missing_or_invalid_phases_are_not_fabricated():
    phases = dict.fromkeys(LABELS, 1.0)
    records = [
        receipt(5000, None),
        receipt(len(LABELS) + 1, {**phases, "private": 1}),
        receipt(len(LABELS), {**phases, LABELS[0]: float("nan")}),
        receipt(len(LABELS), phases),
    ]
    report = collect(map(json.dumps, records))
    assert report["receipt_count"] == 4
    assert report["invalid_count"] == 3
    assert report["first"]["phases_ms"] is None
    assert report["slowest"]["duration_ms"] == 5000
    assert report["slowest"]["phases_ms"] is None
    assert collect([])["status"] == "no_observations"


def test_inconsistent_duration_is_not_valid_phase_evidence():
    report = collect([json.dumps(receipt(4000, dict.fromkeys(LABELS, 1.0)))])
    assert report["invalid_count"] == 1
    assert report["slowest"]["duration_ms"] == 4000
    assert report["slowest"]["phases_ms"] is None


def test_requires_one_positive_workload_count():
    summary = 'SCHEDULED WORKLOAD {"orders": 2}'
    assert expected_receipts(["noise", summary]) == 2
    assert expected_receipts([summary, summary]) is None
    assert expected_receipts(['SCHEDULED WORKLOAD {"orders": true}']) is None
    assert expected_receipts(["SCHEDULED WORKLOAD invalid"]) is None


def test_cli_requires_complete_evidence_for_successful_workload(tmp_path):
    workload = tmp_path / "workload.log"
    workload.write_text('SCHEDULED WORKLOAD {"orders": 2}\n')
    sample = json.dumps(receipt(len(LABELS), dict.fromkeys(LABELS, 1.0))) + "\n"
    command = [
        sys.executable,
        "-m",
        "scripts.collect_webhook_timing",
        "--workload-report",
        str(workload),
    ]
    for count in (0, 1, 2, 3):
        result = subprocess.run(
            command, input=sample * count, text=True, capture_output=True, check=False
        )
        report = json.loads(result.stdout)
        assert report["receipt_count"] == count
        assert report["expected_receipts"] == 2
        assert report["complete"] is (count == 2)
        assert result.returncode == (0 if count == 2 else 1)
