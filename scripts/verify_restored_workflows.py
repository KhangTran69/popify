"""Verify the restored n8n support and exception schedules without targeted triggers."""

import argparse
import json
import os
import time
from datetime import timedelta

import httpx
from sqlalchemy import select

from app.config import settings
from app.db import SessionLocal
from app.models import ActionExecution, Approval, Audit, Case, Order, utcnow
from app.services import decide_approval, execute_approved, process_support, queue_support
from app.services.execution import ATTEMPT_CHECKPOINT

KEY = "ci-n8n-restored-support"
ATTEMPT_KEY = "ci-n8n-restored-interrupted-attempt"
COMPLETED_KEY = "ci-n8n-restored-completed-attempt"


class SimulatedInterruption(BaseException):
    pass


class InterruptedAdapter:
    def execute(self, _request):
        raise SimulatedInterruption


def seed_attempt():
    with SessionLocal() as db:
        assert not db.scalar(select(Case).where(Case.request_key == ATTEMPT_KEY))
        case = queue_support(db, "Where is my order?", None, None, ATTEMPT_KEY)
        process_support(db, case)
        approval = db.scalar(
            select(Approval).where(
                Approval.subject_type == "case",
                Approval.subject_id == case.id,
                Approval.proposed_action == "send_reply",
            )
        )
        assert approval and approval.status == "pending"
        decide_approval(db, approval.id, "approved", "synthetic-ci-operator")
        try:
            execute_approved(db, approval, adapter=InterruptedAdapter(), durable=True)
        except SimulatedInterruption:
            db.rollback()
        else:
            raise AssertionError("Expected simulated worker interruption")
        # Deterministically expire only this synthetic checkpoint before backup.
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert inspect_attempt(pending=True)
    with SessionLocal() as db:
        completed = queue_support(db, "Synthetic completed inquiry", None, None, COMPLETED_KEY)
        process_support(db, completed)
        approval = db.scalar(
            select(Approval).where(
                Approval.subject_type == "case",
                Approval.subject_id == completed.id,
                Approval.proposed_action == "send_reply",
            )
        )
        assert approval and approval.status == "pending"
        decide_approval(db, approval.id, "approved", "synthetic-ci-operator")
        execute_approved(db, approval, durable=True)
        db.commit()
    inspect_completed()
    print("PASS: durable interrupted and completed mock attempts seeded before encrypted backup")


def inspect_completed():
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.request_key == COMPLETED_KEY))
        assert case and case.status == "resolved_mock" and case.attempts == 1
        approval = db.scalar(
            select(Approval).where(
                Approval.subject_type == "case",
                Approval.subject_id == case.id,
                Approval.proposed_action == "send_reply",
            )
        )
        assert approval and approval.actor == "synthetic-ci-operator"
        assert approval.status == "approved" and approval.execution_status == "succeeded"
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        )
        assert execution and execution.state == "succeeded" and execution.attempts == 1
        assert execution.evidence_hash == approval.evidence_hash
        for name in ("approval_approved", "action_attempt_prepared", "action_execution_succeeded"):
            events = list(
                db.scalars(
                    select(Audit).where(
                        Audit.entity_type == "approval",
                        Audit.entity_id == approval.id,
                        Audit.event == name,
                    )
                )
            )
            assert len(events) == 1
        return case.id


def inspect_attempt(*, pending):
    with SessionLocal() as db:
        case = db.scalar(select(Case).where(Case.request_key == ATTEMPT_KEY))
        assert case and case.status == "needs_review"
        approval = db.scalar(
            select(Approval).where(
                Approval.subject_type == "case",
                Approval.subject_id == case.id,
                Approval.proposed_action == "send_reply",
            )
        )
        assert approval and approval.status == "approved" and approval.attempts == 1
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        )
        assert execution and execution.attempts == 1
        assert execution.evidence_hash == approval.evidence_hash
        prepared = list(
            db.scalars(
                select(Audit).where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == approval.id,
                    Audit.event == "action_attempt_prepared",
                )
            )
        )
        assert len(prepared) == 1
        assert not db.scalar(
            select(Audit).where(
                Audit.entity_type == "approval",
                Audit.entity_id == approval.id,
                Audit.event == "action_execution_succeeded",
            )
        )
        if pending:
            assert execution.state == "started" and execution.detail == ATTEMPT_CHECKPOINT
            assert approval.execution_status == "queued"
            return True
        if execution.state == "started":
            return False
        assert execution.state == "ambiguous" and approval.execution_status == "ambiguous"
        assert approval.next_attempt_at is None
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-disposable", action="store_true", required=True)
    parser.add_argument("--attempt-stage", choices=("seed", "pending", "recovered"))
    args = parser.parse_args()
    assert os.environ.get("POPIFY_ENV") == "development" and settings.llm_mode == "mock"
    assert not settings.openai_api_key and not settings.shopify_admin_token
    if args.attempt_stage == "seed":
        seed_attempt()
        return
    if args.attempt_stage == "pending":
        assert inspect_attempt(pending=True)
        inspect_completed()
        print("PASS: interrupted and completed attempts and audit evidence survived source loss")
        return
    started = time.monotonic()
    with httpx.Client(base_url="http://127.0.0.1:8000", timeout=10) as client:
        body = {
            "message": "Where is my order?",
            "order_ref": "#N8N-RESTORE",
            "email": "restore@example.test",
            "request_key": KEY,
        }
        headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
        first = client.post("/api/support", json=body, headers=headers)
        assert first.status_code == 202
        case_id = first.json()["case_id"]
        repeat = client.post("/api/support", json=body, headers=headers)
        assert repeat.status_code == 202 and repeat.json()["case_id"] == case_id
        if args.attempt_stage == "recovered":
            completed_id = inspect_completed()
            replay = client.post(
                "/api/support",
                json={"message": "Synthetic completed inquiry", "request_key": COMPLETED_KEY},
                headers=headers,
            )
            assert replay.status_code == 202 and replay.json()["case_id"] == completed_id
    while time.monotonic() - started < 150:
        with SessionLocal() as db:
            order = db.scalar(select(Order).where(Order.external_id == "ci-n8n-restored-volume"))
            assert order
            case = db.get(Case, case_id)
            assert case
            exceptions = list(
                db.scalars(
                    select(Approval).where(
                        Approval.subject_type == "order",
                        Approval.subject_id == order.id,
                        Approval.proposed_action == "review_delayed_order",
                    )
                )
            )
            replies = list(
                db.scalars(
                    select(Approval).where(
                        Approval.subject_type == "case",
                        Approval.subject_id == case_id,
                        Approval.proposed_action == "send_reply",
                    )
                )
            )
            assert len(exceptions) <= 1 and len(replies) <= 1
            attempt_recovered = args.attempt_stage != "recovered" or inspect_attempt(pending=False)
            if case.status == "needs_review" and exceptions and replies and attempt_recovered:
                assert case.order_id == order.id and case.attempts == 1
                assert all(
                    a.status == "pending" and a.execution_status == "not_started"
                    for a in exceptions + replies
                )
                keys = [f"approval:{a.id}" for a in exceptions + replies]
                assert not list(
                    db.scalars(
                        select(ActionExecution).where(ActionExecution.idempotency_key.in_(keys))
                    )
                )
                print(
                    "PASS: restored support and exception schedules produced unique pending human decisions; no action executed"
                )
                if args.attempt_stage == "recovered":
                    assert inspect_completed() == completed_id
                    print("PASS: restored interrupted attempt quarantined by n8n without replay")
                    print(
                        "PASS: completed mock result and inquiry identity survived resumed polling"
                    )
                print(
                    json.dumps(
                        {
                            "restored_support_and_exception_seconds": round(
                                time.monotonic() - started, 3
                            )
                        }
                    )
                )
                return
        time.sleep(2)
    raise RuntimeError(
        "Restored support or exception scheduler did not complete within 150 seconds"
    )


if __name__ == "__main__":
    main()
