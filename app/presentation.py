"""Small, validated presentation helpers for operator record pages."""

from datetime import datetime
from urllib.parse import urlencode

from app.models import utcnow
from app.privacy import valid_text_fields
from app.services import as_utc

QUEUE_STATES = {
    "orders": {"unfulfilled", "fulfilled", "partial"},
    "cases": {
        "queued",
        "needs_review",
        "resolved_mock",
        "failed",
        "exhausted",
        "recovery",
        "scheduled",
        "eligible",
    },
    "approvals": {"pending", "approved", "rejected"},
    "failures": {
        "failed",
        "retryable",
        "exhausted",
        "ambiguous",
        "evidence_changed",
        "invalid_action",
        "queued",
        "started",
        "disputed",
        "blocked_prior_outcome",
        "reconciled_not_executed",
        "superseded",
        "scheduled",
        "eligible",
        "stale",
        "uncertain",
        "blocked",
    },
    "deliveries": {
        "received",
        "processed",
        "failed",
        "exhausted",
        "recovery",
        "scheduled",
        "eligible",
        "source_conflict",
    },
    "recovery": {"pending", "waiting", "eligible", "exhausted", "stale", "uncertain", "blocked"},
}
DEFAULT_QUEUE = {
    "order": "orders",
    "case": "cases",
    "approval": "approvals",
    "delivery": "deliveries",
}


def record_navigation(query, kind=None):
    """Return safe detail URL suffix and a local back URL."""
    scenario_id = query.get("from_scenario", "")
    if (
        len(scenario_id) <= 10
        and scenario_id.isascii()
        and scenario_id.isdecimal()
        and 0 < int(scenario_id) < 2**31
    ):
        suffix = "?" + urlencode({"from_scenario": str(int(scenario_id))})
        return suffix, f"/demo/scenarios/{int(scenario_id)}"
    demo_id = query.get("from_demo", "")
    if (
        len(demo_id) <= 10
        and demo_id.isascii()
        and demo_id.isdecimal()
        and 0 < int(demo_id) < 2**31
    ):
        suffix = "?" + urlencode({"from_demo": demo_id})
        return suffix, f"/demo/{demo_id}"

    section = query.get("from_queue", "")
    if section not in QUEUE_STATES:
        return "", "/queues/" + DEFAULT_QUEUE.get(kind, "approvals")
    params = {"from_queue": section}
    q = query.get("q", "")
    if q and len(q) <= 150 and valid_text_fields(q):
        params["q"] = q
    status = query.get("status", "")
    if status in QUEUE_STATES[section]:
        params["status"] = status
    page = query.get("page", "")
    if len(page) <= 7 and page.isascii() and page.isdecimal() and 0 < int(page) <= 1000000:
        params["page"] = str(int(page))
    suffix = "?" + urlencode(params)
    base = "/recovery" if section == "recovery" else "/queues/" + section
    back_params = {k: v for k, v in params.items() if k != "from_queue"}
    if section == "recovery" and "status" in back_params:
        back_params["category"] = back_params.pop("status")
    return suffix, base + ("?" + urlencode(back_params) if len(params) > 1 else "")


def retry_guidance(deadline):
    if deadline is None:
        return "Eligible on the next worker run after requeue."
    if as_utc(deadline) > utcnow():
        return "Waiting for the existing backoff deadline. Requeue will not move it earlier."
    return "Eligible now. Requeue makes this available to the next worker run."


def snapshot_utc(value):
    if not value:
        return "Not recorded"
    try:
        return as_utc(datetime.fromisoformat(str(value))).strftime("%d %b %Y · %H:%M UTC")
    except ValueError:
        return str(value)
