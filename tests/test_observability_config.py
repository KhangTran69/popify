import pathlib
import re

import yaml

from app.metrics import record_queue_wait, record_request, render

OBS = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "observability"


def _rules():
    return yaml.safe_load((OBS / "alerts.yml").read_text(encoding="utf-8"))["groups"][0]["rules"]


def test_scrape_config_targets_the_private_metrics_endpoint():
    config = yaml.safe_load((OBS / "prometheus.yml").read_text(encoding="utf-8"))
    assert config["global"]["scrape_interval"] == "15s"
    job = config["scrape_configs"][0]
    assert job["job_name"] == "popify-api"
    assert job["metrics_path"] == "/metrics"
    assert job["static_configs"][0]["targets"] == ["api:8000"]


def test_alert_rules_are_actionable():
    rules = _rules()
    assert {rule["labels"]["severity"] for rule in rules} >= {"warning", "critical"}
    for rule in rules:
        assert rule["for"]
        assert rule["annotations"]["summary"]
    queue = [rule for rule in rules if "queue_wait" in rule["expr"]]
    assert queue and "histogram_quantile(0.95" in queue[0]["expr"]
    assert "> 120" in queue[0]["expr"]


def test_every_referenced_metric_exists_in_the_exposition():
    record_request("GET", "/health", 200, 5)
    record_queue_wait("orders", 30)
    emitted = {line.split("{")[0].split(" ")[0] for line in render().splitlines()
               if line and not line.startswith("#")}
    referenced = set()
    for rule in _rules():
        referenced.update(re.findall(r"commerceops_[a-z_]+", rule["expr"]))
    assert referenced <= emitted
