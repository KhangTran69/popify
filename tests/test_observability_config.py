import pathlib
import re

import yaml

from app.metrics import record_queue_wait, record_request
from tests.conftest import client

OBS = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "observability"


ALERT_NAMES = [
    "PopifyApiDown",
    "PopifyApiScrapeMissing",
    "PopifyHttp5xxRatioHigh",
    "PopifyAdmissionCapacityRejected",
    "PopifyQueueWaitP95High",
    "PopifyQueueTimingInvalid",
    "PopifyWebhookAcknowledgmentP95High",
    "PopifyDatabaseMetricsUnavailable",
    "PopifyEligibleQueueOverdue",
    "PopifyQueueTimestampInvalid",
    "PopifyWorkerAttention",
    "PopifyRecoveryAttention",
    "PopifyQueueExhausted",
    "PopifyDispatchFailures",
    "PopifyHumanReviewTimestampInvalid",
    "PopifyHumanReviewOverdue",
    "PopifyWebhookTimingInvalid",
    "PopifyWorkerTimestampInvalid",
]

EXPECTED_RULES = {
    "PopifyApiDown": {
        "expr": 'up{job="popify-api"} == 0',
        "for": "2m",
        "severity": "critical",
    },
    "PopifyApiScrapeMissing": {
        "expr": 'absent(up{job="popify-api"})',
        "for": "2m",
        "severity": "critical",
    },
    "PopifyHttp5xxRatioHigh": {
        "expr": 'sum(rate(commerceops_http_requests_total{status=~"5.."}[5m])) / sum(rate(commerceops_http_requests_total[5m])) > 0.05',
        "for": "10m",
        "severity": "warning",
    },
    "PopifyAdmissionCapacityRejected": {
        "expr": 'increase(popify_admission_rejections_total{job="popify-api",reason=~"login_capacity|mutation_capacity"}[5m]) > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyQueueWaitP95High": {
        "expr": (
            'round(sum by (kind) (rate(commerceops_queue_wait_seconds_bucket{job="popify-api",le="120"}[10m])) '
            '/ sum by (kind) (rate(commerceops_queue_wait_seconds_count{job="popify-api"}[10m])), 1e-9) < 0.95'
        ),
        "for": "10m",
        "severity": "critical",
    },
    "PopifyQueueTimingInvalid": {
        "expr": 'increase(popify_invalid_queue_wait_samples_total{job="popify-api"}[10m]) > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyWebhookAcknowledgmentP95High": {
        "expr": (
            'round(sum(rate(popify_shopify_webhook_acknowledgment_seconds_bucket{job="popify-api",le="0.5"}[10m])) '
            '/ sum(rate(popify_shopify_webhook_acknowledgment_seconds_count{job="popify-api"}[10m])), 1e-9) < 0.95'
        ),
        "for": "1m",
        "severity": "warning",
    },
    "PopifyDatabaseMetricsUnavailable": {
        "expr": 'popify_database_metrics_available{job="popify-api"} == 0',
        "for": "1m",
        "severity": "critical",
    },
    "PopifyEligibleQueueOverdue": {
        "expr": 'popify_queue_oldest_due_seconds{job="popify-api"} >= 120',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyQueueTimestampInvalid": {
        "expr": 'popify_queue_invalid_timestamp_items{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyWorkerAttention": {
        "expr": 'popify_worker_attention{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyRecoveryAttention": {
        "expr": 'popify_recovery_attention_items{job="popify-api"} > 0',
        "for": "1m",
        "severity": "critical",
    },
    "PopifyQueueExhausted": {
        "expr": 'popify_queue_exhausted_items{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyDispatchFailures": {
        "expr": 'increase(popify_dispatch_attempts_total{job="popify-api",outcome="failed"}[5m]) > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyHumanReviewTimestampInvalid": {
        "expr": 'popify_human_review_invalid_timestamp_items{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyHumanReviewOverdue": {
        "expr": 'popify_human_review_overdue{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyWebhookTimingInvalid": {
        "expr": 'increase(popify_invalid_webhook_ack_samples_total{job="popify-api"}[10m]) > 0',
        "for": "1m",
        "severity": "warning",
    },
    "PopifyWorkerTimestampInvalid": {
        "expr": 'popify_worker_invalid_timestamp_items{job="popify-api"} > 0',
        "for": "1m",
        "severity": "warning",
    },
}


def _config():
    return yaml.safe_load((OBS / "prometheus.yml").read_text(encoding="utf-8"))


def _alert_groups():
    return yaml.safe_load((OBS / "alerts.yml").read_text(encoding="utf-8"))["groups"]


def _rules():
    groups = _alert_groups()
    assert len(groups) == 1
    return groups[0]["rules"]


def test_scrape_config_targets_the_private_metrics_endpoint():
    config = _config()
    assert config["global"]["scrape_interval"] == "15s"
    job = config["scrape_configs"][0]
    assert job["job_name"] == "popify-api"
    assert job["metrics_path"] == "/metrics"
    assert job["static_configs"][0]["targets"] == ["api:8000"]


def test_rule_files_load_the_alert_rules():
    assert _config()["rule_files"] == ["alerts.yml"]


def test_alert_rules_match_the_exact_expected_content():
    groups = _alert_groups()
    assert len(groups) == 1

    rules = groups[0]["rules"]
    assert [rule["alert"] for rule in rules] == ALERT_NAMES

    by_name = {rule["alert"]: rule for rule in rules}
    for name in ALERT_NAMES:
        rule = by_name[name]
        expected = EXPECTED_RULES[name]
        assert rule["expr"] == expected["expr"]
        assert rule["for"] == expected["for"]
        assert rule["labels"]["severity"] == expected["severity"]
        summary = rule["annotations"]["summary"]
        assert isinstance(summary, str) and summary.strip()


def test_api_down_alert_targets_the_scrape_job():
    api_down = next(rule for rule in _rules() if rule["alert"] == "PopifyApiDown")
    match = re.fullmatch(r'up\{job="([^"]+)"\} == 0', api_down["expr"])
    assert match is not None
    assert match.group(1) == _config()["scrape_configs"][0]["job_name"]


def test_every_referenced_metric_exists_in_the_exposition():
    record_request("GET", "/health", 200, 5)
    record_queue_wait("orders", 30)
    response = client.get("/metrics")
    assert response.status_code == 200
    emitted = {
        line.split("{")[0].split(" ")[0]
        for line in response.text.splitlines()
        if line and not line.startswith("#")
    }
    referenced = set()
    for rule in _rules():
        referenced.update(re.findall(r"(?:commerceops|popify)_[a-z_]+", rule["expr"]))
    assert referenced <= emitted
