"""Synthetic cohort reporting uses persisted evidence, never raw inquiry data."""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import Approval, Audit, Case
from scripts.pilot_evidence import summarize_synthetic_support
from tests.workflows_common import TestingSession, client, sign_in


def test_synthetic_evidence_counts_outcomes_and_refuses_missing_evidence(monkeypatch):
    monkeypatch.setenv("POPIFY_CONFIRM_DISPOSABLE", "1")
    monkeypatch.setattr(settings, "llm_mode", "mock")
    token = sign_in()
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    keys = ["pilot-evidence-a", "pilot-evidence-b"]
    for key in keys:
        result = client.post(
            "/support",
            data={"csrf_token": token, "request_key": key, "message": "Private synthetic message"},
            follow_redirects=False,
        )
        assert result.status_code == 303
        assert (
            client.post("/api/n8n/triage-next", headers=headers).json()["status"] == "needs_review"
        )
    with TestingSession() as db:
        approval_ids = list(db.scalars(select(Approval.id).order_by(Approval.id)))
    for approval_id, decision in zip(approval_ids, ["approved", "rejected"], strict=True):
        assert (
            client.post(
                f"/approvals/{approval_id}/decision",
                data={"csrf_token": token, "decision": decision},
                follow_redirects=False,
            ).status_code
            == 303
        )
    assert client.post("/api/n8n/delayed-exceptions", headers=headers).status_code == 200
    with TestingSession() as db:
        report = summarize_synthetic_support(db, keys)
        assert report["case_outcomes"]["mock_success"] == 1
        assert report["case_outcomes"]["rejected"] == 1
        assert report["durations_seconds"]["request_to_decision"]["samples"] == 2
        assert "Private synthetic message" not in json.dumps(report)
        assert keys[0] not in json.dumps(report)
        assert report["active_human_handling_time"] == "not measured"
        success_event = db.scalar(
            select(Audit).where(Audit.event == "action_execution_succeeded")
        )
        original_time = success_event.created_at
        success_event.created_at -= timedelta(days=1)
        db.commit()
        reversed_time = summarize_synthetic_support(db, keys)
        assert reversed_time["case_outcomes"]["inconsistent"] == 1
        assert reversed_time["case_outcomes"]["mock_success"] == 0
        success_event.created_at = original_time
        db.commit()
        db.delete(success_event)
        db.commit()
        broken = summarize_synthetic_support(db, keys)
        assert broken["case_outcomes"]["inconsistent"] == 1
        assert broken["case_outcomes"]["mock_success"] == 0
        assert broken["durations_seconds"]["queue_to_mock_success"]["samples"] == 0
        assert db.scalar(select(Case).where(Case.request_key == keys[0])).status == "resolved_mock"
        with pytest.raises(ValueError, match="incomplete"):
            summarize_synthetic_support(db, [*keys, "missing"])
        with pytest.raises(ValueError, match="unique"):
            summarize_synthetic_support(db, [keys[0], keys[0]])
        monkeypatch.delenv("POPIFY_CONFIRM_DISPOSABLE")
        with pytest.raises(RuntimeError, match="disposable"):
            summarize_synthetic_support(db, keys)
