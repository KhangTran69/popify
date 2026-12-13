"""Workflows: operator console, dashboard, journey and guided-demo/preview tests."""

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app import main
from app.config import settings
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Delivery,
    Order,
    utcnow,
)
from app.operations import workflow_activity
from app.routes import demo as demo_module
from app.services import (
    audit,
    create_support_case,
    decide_approval,
    execute_approved,
    reconcile_approval_execution,
    refresh_approval,
)
from app.services import (
    create_approval as service_create_approval,
)
from app.workers import heartbeat
from tests.workflows_common import (  # noqa: F401 - shared engine, client and helpers
    TestingSession,
    clean_database,
    client,
    create_approval,
    make_ambiguous_approval,
    run_due,
    sig,
    sign_in,
)


def test_preview_scenario_page_shows_correlated_journey_and_reconciliation_form(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval = create_preview_scenario(db, "ambiguous", actor="operator")
        approval_id = approval.id
        correlation_id = approval.supporting_facts["correlation_id"]
    page = client.get(f"/demo/scenarios/{approval_id}")
    assert page.status_code == 200
    approval_detail = client.get(f"/approvals/{approval_id}").text
    assert 'href="#approval-actions"' in approval_detail
    assert 'id="approval-actions"' in approval_detail
    assert f"{correlation_id}" in page.text
    assert "/orders/" in page.text and "/cases/" in page.text
    assert "Journey history" in page.text
    assert "Append operator reconciliation" in page.text
    assert f"from_scenario={approval_id}" in page.text
    assert "Customer inquiry: Synthetic ambiguous support request" in page.text
    assert "automation saved an order status reply draft. Preview does not run n8n." in page.text
    assert "Approved · send reply by operator" in page.text
    assert "Mock execution: ambiguous after 1 attempt." in page.text
    result = client.post(
        f"/approvals/{approval_id}/reconcile?from_scenario={approval_id}",
        data={
            "csrf_token": token,
            "scenario_id": approval_id,
            "outcome": "still_unknown",
            "explanation": "Synthetic evidence leaves the outcome unknown.",
            "reference": "",
        },
        follow_redirects=False,
    )
    assert result.status_code == 303
    assert result.headers["location"] == f"/demo/scenarios/{approval_id}"
    refreshed = client.get(result.headers["location"])
    assert "Outcome remains unknown" in refreshed.text
    assert "Append operator reconciliation" in refreshed.text
    assert "no provider was queried" in refreshed.text

    # A confirmed non-execution returns to the same scenario and offers only
    # a new pending decision, never a retry of the ambiguous execution.
    with TestingSession() as db:
        confirmed = create_preview_scenario(db, "ambiguous", actor="operator")
        confirmed_id = confirmed.id
    reconciled = client.post(
        f"/approvals/{confirmed_id}/reconcile?from_scenario={confirmed_id}",
        data={
            "csrf_token": token,
            "scenario_id": confirmed_id,
            "outcome": "confirmed_not_executed",
            "explanation": "Synthetic review confirms no mock execution was saved.",
            "reference": "SYNTH-FRESH-APPROVAL",
        },
        follow_redirects=False,
    )
    assert reconciled.headers["location"] == f"/demo/scenarios/{confirmed_id}"
    assert "Create a fresh pending approval" in client.get(reconciled.headers["location"]).text
    reconciled_detail = client.get(f"/approvals/{confirmed_id}").text
    assert 'href="#approval-actions"' in reconciled_detail
    assert 'id="approval-actions"' in reconciled_detail
    replacement = client.post(
        f"/approvals/{confirmed_id}/refresh?from_scenario={confirmed_id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert replacement.status_code == 303
    assert replacement.headers["location"].startswith("/demo/scenarios/")
    replacement_page = client.get(replacement.headers["location"])
    assert (
        "Review the evidence and approve or reject the pending decision." in replacement_page.text
    )
    replacement_id = int(replacement.headers["location"].rsplit("/", 1)[1])
    completed = client.post(
        f"/approvals/{replacement_id}/decision?from_scenario={replacement_id}",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert completed.status_code == 303
    result_page = client.get(completed.headers["location"])
    assert "Recovery completed through a fresh approval" in result_page.text
    assert f"Approval #{confirmed_id} has a persisted ambiguous execution" in result_page.text
    assert f"Approval #{replacement_id} then captured fresh evidence" in result_page.text
    assert "No provider or live workflow was called" not in result_page.text
    assert (
        f"Original ambiguous execution and assertion · approval #{confirmed_id}" in result_page.text
    )
    assert f"Fresh decision and saved result · approval #{replacement_id}" in result_page.text

    # New contradictory evidence on the original attempt supersedes the earlier
    # non-execution assertion. The fresh execution stays persisted, but the
    # reviewer must no longer see the overall recovery as cleanly complete.
    disputed = client.post(
        f"/approvals/{confirmed_id}/reconcile?from_scenario={replacement_id}",
        data={
            "csrf_token": token,
            "scenario_id": replacement_id,
            "outcome": "confirmed_completed",
            "explanation": "Later synthetic evidence contradicts the earlier assertion.",
            "reference": "SYNTH-CONFLICT",
        },
        follow_redirects=False,
    )
    assert disputed.status_code == 303
    disputed_page = client.get(disputed.headers["location"])
    assert "Recovery blocked by unresolved earlier evidence" in disputed_page.text
    assert f"Review blocking approval #{confirmed_id}" in disputed_page.text
    assert "execution remains separately persisted as succeeded" in disputed_page.text


def test_preview_reviewer_never_claims_success_without_persisted_execution(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    sign_in()
    with TestingSession() as db:
        approval = create_preview_scenario(db, "pending", actor="operator")
        approval.status = "approved"
        approval.execution_status = "succeeded"
        approval.attempts = 1
        approval_id = approval.id
        db.commit()

    page = client.get(f"/demo/scenarios/{approval_id}")
    assert page.status_code == 200
    assert "Successful execution record missing" in page.text
    assert "no successful persisted execution record exists" in page.text
    assert "Local mock outcome persisted" not in page.text


def test_stale_preview_approval_submission_after_rejection_is_idempotent(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval = start_preview_scenario(db, "pending", "operator")
        approval_id = approval.id

    rejected = client.post(
        f"/approvals/{approval_id}/decision",
        data={"csrf_token": token, "decision": "rejected"},
        follow_redirects=False,
    )
    assert rejected.status_code == 303
    replayed = client.post(
        f"/approvals/{approval_id}/decision",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert replayed.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.status == "rejected"
        assert db.scalar(select(ActionExecution)) is None


def test_preview_scenario_approval_revision_pager_labels_match_direction(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    sign_in()
    with TestingSession() as db:
        previous = start_preview_scenario(db, "pending", "operator")
        original_id = previous.id
        for revision in range(2, 22):
            previous.status = "superseded"
            replacement = service_create_approval(
                db,
                previous.kind,
                previous.subject_type,
                previous.subject_id,
                previous.proposed_action,
                previous.supporting_facts,
                revision=revision,
            )
            previous.replacement_approval_id = replacement.id
            previous = replacement
        db.commit()

    first_page = client.get(f"/demo/scenarios/{original_id}?revision_page=1")
    older_page = client.get(f"/demo/scenarios/{original_id}?revision_page=2")
    assert (
        'href="?revision_page=2&amp;reconciliation_page=1&amp;audit_page=1">Older revisions</a>'
        in first_page.text
    )
    assert (
        'href="?revision_page=1&amp;reconciliation_page=1&amp;audit_page=1">Newer revisions</a>'
        in older_page.text
    )
    assert f"Current approval #{previous.id}" in older_page.text


def test_search_filter_pagination_and_unknown_page():
    sign_in()
    with TestingSession() as db:
        for i in range(15):
            db.add(
                Order(
                    external_id=f"page-{i}",
                    order_number=f"#PAGE-{i}",
                    email="buyer@example.test",
                    fulfillment_status="fulfilled",
                    payload={},
                )
            )
        db.commit()
    first = client.get("/queues/orders?q=PAGE&status=fulfilled")
    second = client.get("/queues/orders?q=PAGE&status=fulfilled&page=2")
    assert first.status_code == second.status_code == 200
    assert "Page 1 of 2" in first.text and "Page 2 of 2" in second.text
    assert "No matching records" in client.get("/queues/orders?q=absent").text
    assert client.get("/queues/orders?page=0").status_code == 422
    assert client.get("/queues/unknown").status_code == 404


def test_queue_context_survives_detail_navigation_and_approval_facts_are_grouped():
    sign_in()
    with TestingSession() as db:
        order = Order(external_id="context-1", order_number="#CONTEXT-1", payload={})
        db.add(order)
        db.flush()
        approval = create_approval(
            db,
            "support",
            "order",
            order.id,
            "send_reply",
            {
                "order_number": order.order_number,
                "category": "order_status",
                "confidence": 80,
                "draft": "A grounded draft.",
                "missing_info": "Verified order reference",
            },
        )
        db.commit()
        order_id, approval_id = order.id, approval.id

    queue = client.get("/queues/orders?q=CONTEXT&status=unfulfilled&page=1")
    assert (
        f"/orders/{order_id}?from_queue=orders&amp;q=CONTEXT&amp;status=unfulfilled&amp;page=1"
        in queue.text
    )
    detail = client.get(
        f"/approvals/{approval_id}?from_queue=approvals&q=send_reply&status=pending&page=2"
    )
    assert 'href="/queues/approvals?q=send_reply&amp;status=pending&amp;page=2"' in detail.text
    assert "Verified order context" in detail.text
    assert "Triage assessment" in detail.text
    assert "Draft response" in detail.text and "A grounded draft." in detail.text
    assert "Information gaps" in detail.text


def test_approval_snapshots_request_policy_and_delay_evidence():
    sign_in()
    with TestingSession() as db:
        order = Order(
            external_id="snapshot-1",
            order_number="#SNAPSHOT-1",
            email="buyer@example.test",
            fulfillment_status="unfulfilled",
            created_at=utcnow() - timedelta(hours=72),
            payload={},
        )
        db.add(order)
        db.commit()
        support = create_support_case(db, "Where is my order?", order.order_number, order.email)
        approval = db.scalar(
            select(Approval).where(
                Approval.subject_type == "case",
                Approval.subject_id == support.id,
                Approval.proposed_action == "send_reply",
            )
        )
        assert approval.supporting_facts["customer_message"] == "Where is my order?"
        assert approval.supporting_facts["policy"] == settings.store_policies["order_status"]
        support_id = approval.id
        order_id = order.id
    support_page = client.get(f"/approvals/{support_id}").text
    assert "Captured when this approval was created" in support_page
    assert "Where is my order?" in support_page
    assert settings.store_policies["order_status"] in support_page

    response = client.post(
        "/api/n8n/delayed-exceptions",
        headers={"X-N8N-Secret": settings.n8n_webhook_secret},
    )
    assert response.status_code == 200
    with TestingSession() as db:
        delayed = db.scalar(
            select(Approval).where(
                Approval.subject_type == "order",
                Approval.subject_id == order_id,
                Approval.proposed_action == "review_delayed_order",
            )
        )
        assert delayed.supporting_facts["hours_threshold"] == settings.order_delay_hours
        delay_id = delayed.id
    delay_page = client.get(f"/approvals/{delay_id}").text
    assert "Applicable delay rule" in delay_page
    assert f"{settings.order_delay_hours} hours" in delay_page
    assert "Related support draft" not in delay_page


def test_navigation_survives_decision_retry_and_related_links():
    token = sign_in()
    with TestingSession() as db:
        order = Order(external_id="nav-1", order_number="#NAV-1", payload={})
        db.add(order)
        db.flush()
        approval = create_approval(
            db,
            "exception",
            "order",
            order.id,
            "review_delayed_order",
            {"order_number": order.order_number, "hours_threshold": 48},
        )
        db.commit()
        approval_id, order_id = approval.id, order.id
    context = "?from_queue=approvals&q=review&status=pending&page=1"
    detail = client.get(f"/approvals/{approval_id}{context}").text
    assert (
        f"/orders/{order_id}?from_queue=approvals&amp;q=review&amp;status=pending&amp;page=1"
        in detail
    )
    response = client.post(
        f"/approvals/{approval_id}/decision{context}",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/approvals/{approval_id}{context}"
    assert (
        'href="/queues/approvals?q=review&amp;status=pending&amp;page=1"'
        in client.get(response.headers["location"]).text
    )

    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        approval.execution_status = "exhausted"
        approval.next_attempt_at = None
        db.commit()
    failure_context = "?from_queue=failures&q=review&status=exhausted&page=1"
    failure_page = client.get(f"/approvals/{approval_id}{failure_context}").text
    assert "Eligible on the next worker run after requeue" in failure_page
    retried = client.post(
        f"/approvals/{approval_id}/retry{failure_context}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert retried.headers["location"] == f"/approvals/{approval_id}{failure_context}"
    changed_context = "?from_queue=failures&q=review&status=evidence_changed&page=1"
    changed_page = client.get(f"/approvals/{approval_id}{changed_context}").text
    assert 'href="/queues/failures?q=review&amp;status=evidence_changed&amp;page=1"' in changed_page
    invalid = client.get(
        f"/approvals/{approval_id}?from_queue=//evil.test&status=exhausted&page=-1"
    ).text
    assert 'href="/queues/approvals"' in invalid


def test_record_journey_is_readable_paginated_and_preserves_queue_context():
    sign_in()
    with TestingSession() as db:
        order = Order(external_id="journey-1", order_number="#JOURNEY-1", payload={})
        db.add(order)
        db.flush()
        for index in range(45):
            db.add(
                Audit(
                    correlation_id="journey:1",
                    entity_type="order",
                    entity_id=order.id,
                    event="approval_requested" if index == 44 else "order_updated",
                    actor="worker",
                    details={"sequence": index},
                )
            )
        db.commit()
        order_id = order.id
    context = "from_queue=orders&q=JOURNEY&status=unfulfilled&page=2"
    first = client.get(f"/orders/{order_id}?{context}")
    assert first.status_code == 200
    assert "Operational journey" in first.text
    assert "Human review requested" in first.text
    assert "CURRENT STATE" in first.text and "Next supported action" in first.text
    assert f"?{context.replace('&', '&amp;')}&amp;journey_page=2" in first.text
    older = client.get(f"/orders/{order_id}?{context}&journey_page=2")
    assert "Page 2 of 2" in older.text
    assert f"/orders/{order_id}?{context.replace('&', '&amp;')}" in older.text


def test_order_journey_reaches_cases_and_approvals_beyond_old_caps():
    sign_in()
    with TestingSession() as db:
        order = Order(external_id="large-journey", order_number="#LARGE-JOURNEY", payload={})
        db.add(order)
        db.flush()
        first_approval_id = None
        for index in range(105):
            support = Case(
                order_id=order.id, message=f"Synthetic request {index}", status="needs_review"
            )
            db.add(support)
            db.flush()
            approval = Approval(
                kind="support",
                subject_type="case",
                subject_id=support.id,
                proposed_action="send_reply",
                status="pending",
            )
            db.add(approval)
            db.flush()
            if index == 0:
                first_approval_id = approval.id
            db.add(
                Audit(
                    correlation_id=f"large-journey:{index}",
                    entity_type="case",
                    entity_id=support.id,
                    event="inquiry_queued",
                    actor="system",
                    details={},
                )
            )
        db.commit()
        order_id = order.id

    first = client.get(f"/orders/{order_id}?from_queue=orders&q=LARGE&page=2")
    assert "Related approvals · 105 total" in first.text
    assert "Page 1 of 6" in first.text
    oldest = client.get(
        f"/orders/{order_id}?from_queue=orders&q=LARGE&page=2&related_page=6&journey_page=3"
    )
    assert f"/approvals/{first_approval_id}?from_queue=orders&amp;q=LARGE&amp;page=2" in oldest.text
    assert "Page 6 of 6" in oldest.text
    assert "Page 3 of 3" in oldest.text


def test_guided_rejection_stops_outcome_and_links_back_to_run():
    from app.models import Case

    token = sign_in()
    started = client.post("/demo/start", data={"csrf_token": token}, follow_redirects=False)
    delivery_id = int(started.headers["location"].rsplit("/", 1)[1])
    with TestingSession() as db:
        delivery = db.get(Delivery, delivery_id)
        delivery.status = "processed"
        order = Order(
            shop_domain=delivery.shop_domain,
            external_id=str(delivery.payload["id"]),
            order_number=delivery.payload["name"],
            payload={},
        )
        db.add(order)
        db.flush()
        create_approval(
            db,
            "exception",
            "order",
            order.id,
            "review_delayed_order",
            {"order_number": order.order_number},
        )
        case = Case(
            message="Where is my order?",
            status="needs_review",
            request_key=f"guided-support:{delivery_id}",
            order_id=order.id,
        )
        db.add(case)
        db.flush()
        reply = create_approval(
            db,
            "support",
            "case",
            case.id,
            "send_reply",
            {"order_number": order.order_number, "correlation_id": f"guided-support:{delivery_id}"},
        )
        db.commit()
        reply_id = reply.id
    rejected = client.post(
        f"/approvals/{reply_id}/decision?from_demo={delivery_id}",
        data={"csrf_token": token, "decision": "rejected"},
        follow_redirects=False,
    )
    assert rejected.headers["location"] == f"/approvals/{reply_id}?from_demo={delivery_id}"
    assert f'href="/demo/{delivery_id}"' in client.get(rejected.headers["location"]).text
    demo = client.get(f"/demo/{delivery_id}").text
    assert "Stopped · approval rejected" in demo
    assert "No mock reply will run" in demo


def test_guided_demo_requires_auth_and_csrf_and_runs_n8n(monkeypatch):
    import re
    from types import SimpleNamespace

    assert client.get("/demo", follow_redirects=False).status_code == 401
    login_page = client.get("/login")
    token = re.search(r'name="csrf_token" value="([^"]+)', login_page.text).group(1)
    assert client.post("/demo/start", data={"csrf_token": token}).status_code == 401

    token = sign_in()
    assert client.post("/demo/start", data={"csrf_token": "wrong"}).status_code == 403
    started = client.post("/demo/start", data={"csrf_token": token}, follow_redirects=False)
    assert started.status_code == 303
    run_url = started.headers["location"]
    intro = client.get("/demo", follow_redirects=False)
    assert intro.status_code == 200 and "Start guided demo" in intro.text
    another = client.post("/demo/start", data={"csrf_token": token}, follow_redirects=False)
    assert another.status_code == 303 and another.headers["location"] != run_url
    page = client.get(run_url)
    assert page.status_code == 200
    assert "Queued for n8n" in page.text
    assert "No real customer actions" in page.text
    delivery_id = int(run_url.rsplit("/", 1)[1])
    with TestingSession() as db:
        delivery = db.get(Delivery, delivery_id)
        assert delivery is not None and delivery.status == "received"
        correlation_id = delivery.webhook_id

    calls = []

    def fake_post(url, timeout):
        calls.append((url, timeout))
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(demo_module.httpx, "post", fake_post)
    result = client.post(f"{run_url}/run/order", data={"csrf_token": token}, follow_redirects=False)
    assert result.status_code == 303
    assert calls == [(f"{settings.n8n_base_url}/webhook/commerceops/orders/process", 15)]
    with TestingSession() as db:
        from app.models import Audit

        event = db.scalar(
            select(Audit).where(Audit.event == "guided_demo_triggered").order_by(Audit.id.desc())
        )
        assert event.correlation_id == correlation_id
    assert client.post(f"{run_url}/run/order", data={"csrf_token": "wrong"}).status_code == 403


def test_csrf_rejects_approval_and_retry_and_demo_mutation():
    sign_in()
    for endpoint, data in [
        ("/approvals/1/decision", {"decision": "approved"}),
        ("/approvals/1/retry", {}),
        ("/api/demo/order", {}),
    ]:
        assert client.post(endpoint, data={**data, "csrf_token": "wrong"}).status_code == 403


def test_configuration_rejects_invalid_mock_and_retry_limits():
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError):
        Settings(mock_action_failures=11)
    with pytest.raises(ValidationError):
        Settings(order_delay_hours=0)


def test_dashboard_distinguishes_worker_failure_from_business_completion():
    from app.models import Case

    sign_in()
    with TestingSession() as db:
        db.add(
            Case(
                message="retry me",
                status="failed",
                attempts=1,
                next_attempt_at=utcnow() - timedelta(minutes=1),
            )
        )
        db.add(
            Delivery(
                webhook_id="waiting",
                topic="orders/create",
                shop_domain="demo.myshopify.com",
                payload={},
                status="received",
                received_at=utcnow() - timedelta(minutes=7),
            )
        )
        db.commit()
        audit(db, "workflow", 2, "guided_demo_triggered")
        db.commit()
        assert workflow_activity(db)[1]["last"] is None
        heartbeat(db, 2, {"status": "failed"}, failed=True)
        activity = workflow_activity(db)[1]
        assert activity["last"].event == "work_failed"
        assert activity["success"] is None
    page = client.get("/")
    assert page.status_code == 200
    assert "Retries eligible now" in page.text
    assert "1</strong><span>Retries eligible now" in page.text
    assert "Oldest intake queue age" in page.text
    assert "Last worker failure" in page.text
    assert "items need recovery or monitoring" in page.text


def test_dashboard_recovery_counts_link_to_the_complete_matching_queues():
    from app.models import Case

    sign_in()
    with TestingSession() as db:
        failed_case = Case(message="retry support", status="failed", attempts=1)
        exhausted_case = Case(message="exhausted support", status="exhausted", attempts=3)
        db.add_all(
            [
                failed_case,
                exhausted_case,
                Delivery(
                    webhook_id="retry-delivery",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    payload={},
                    status="failed",
                    attempts=1,
                ),
                Delivery(
                    webhook_id="exhausted-delivery",
                    topic="orders/create",
                    shop_domain="demo.myshopify.com",
                    payload={},
                    status="exhausted",
                    attempts=3,
                ),
            ]
        )
        db.commit()
        failed_case_id = failed_case.id
        exhausted_case_id = exhausted_case.id
    dashboard = client.get("/")
    recovery = client.get("/recovery")
    assert 'href="/recovery?category=eligible">Eligible 2</a>' in dashboard.text
    assert 'href="/recovery?category=exhausted">Exhausted 2</a>' in dashboard.text
    assert f"Support case #{failed_case_id}" in recovery.text
    assert f"Support case #{exhausted_case_id}" in recovery.text
    assert "retry-delivery" in recovery.text and "exhausted-delivery" in recovery.text


def test_recovery_workspace_preserves_category_search_and_page_context():
    sign_in()
    with TestingSession() as db:
        db.add(
            Case(
                message="find me",
                status="failed",
                attempts=1,
                failure_detail="Distinct recovery reason",
            )
        )
        db.commit()
        case_id = db.scalar(select(Case.id))
    response = client.get("/recovery?category=eligible&q=Distinct&page=1")
    assert response.status_code == 200
    assert f"/cases/{case_id}?from_queue=recovery" in response.text
    detail = client.get(f"/cases/{case_id}?from_queue=recovery&q=Distinct&status=eligible&page=1")
    assert 'href="/recovery?q=Distinct&amp;page=1&amp;category=eligible"' in detail.text


def test_recovery_workspace_prioritizes_uncertain_pending_then_oldest_actionable():
    from app.recovery import recovery_page

    now = utcnow()
    with TestingSession() as db:
        db.add_all(
            [
                Case(id=701, message="Synthetic uncertain inquiry"),
                Case(id=702, message="Synthetic pending inquiry"),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=701,
                    proposed_action="send_reply",
                    status="approved",
                    execution_status="ambiguous",
                    created_at=now - timedelta(days=1),
                ),
                Approval(
                    kind="support",
                    subject_type="case",
                    subject_id=702,
                    proposed_action="send_reply",
                    status="pending",
                    execution_status="not_started",
                    created_at=now - timedelta(days=4),
                ),
                Case(
                    message="waiting older",
                    status="failed",
                    attempts=1,
                    next_attempt_at=now + timedelta(minutes=4),
                    created_at=now - timedelta(days=10),
                ),
            ]
        )
        db.commit()
        rows, total, _, _ = recovery_page(db, now=now)
    assert total == 3
    assert [row["category"] for row in rows] == ["uncertain", "pending", "waiting"]
    assert "Reconcile the outcome" in rows[0]["next_action"]


def test_recovery_marks_new_revision_blocked_when_prior_action_is_ambiguous():
    from app.recovery import recovery_page

    with TestingSession() as db:
        prior = Approval(
            kind="support",
            subject_type="case",
            subject_id=704,
            proposed_action="send_reply",
            revision=1,
            status="approved",
            execution_status="ambiguous",
        )
        db.add(prior)
        db.flush()
        db.add(
            ActionExecution(idempotency_key=f"approval:{prior.id}", state="ambiguous", attempts=1)
        )
        db.add(
            Approval(
                kind="exception",
                subject_type="case",
                subject_id=704,
                proposed_action="review_refund_request",
                revision=2,
                status="pending",
            )
        )
        db.commit()
        rows, _, _, _ = recovery_page(db, category="blocked")
    blocked = next(row for row in rows if row["label"].startswith("Approval #"))
    assert blocked["category"] == "blocked"
    assert blocked["prior_terminal"] is True
    assert "cannot act" in blocked["next_action"]


def test_preview_scenario_uses_request_scoped_outcome_without_mutating_settings(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    before = (
        settings.mock_action_failures,
        settings.mock_action_ambiguous,
        settings.max_action_attempts,
    )
    with TestingSession() as db:
        approval = create_preview_scenario(db, "ambiguous")
        assert approval.execution_status == "ambiguous"
    assert before == (
        settings.mock_action_failures,
        settings.mock_action_ambiguous,
        settings.max_action_attempts,
    )


def test_preview_exhaustion_recovery_runs_one_explicit_attempt_and_persists_result(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    monkeypatch.setattr(settings, "mock_action_failures", 0)
    monkeypatch.setattr(settings, "mock_action_ambiguous", False)
    token = sign_in()
    with TestingSession() as db:
        approval = create_preview_scenario(db, "exhausted")
        approval_id = approval.id
        budget = settings.max_action_attempts
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert approval.attempts == budget
        assert execution.state == "exhausted" and execution.attempts == budget
        assert (
            db.scalar(
                select(func.count())
                .select_from(Audit)
                .where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == approval_id,
                    Audit.event == "action_execution_attempt_exhausted",
                )
            )
            == budget
        )
    detail = client.get(f"/approvals/{approval_id}")
    assert "Queue action retry" in detail.text
    queued = client.post(
        f"/approvals/{approval_id}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert queued.status_code == 303
    detail = client.get(queued.headers["location"])
    assert "Run due local mock attempt" in detail.text
    result = client.post(
        f"/approvals/{approval_id}/preview-run", data={"csrf_token": token}, follow_redirects=False
    )
    assert result.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert approval.execution_status == "succeeded"
        assert approval.attempts == budget + 1
        assert execution.state == "succeeded" and execution.attempts == budget + 1


def test_preview_retry_rejects_attempt_before_persisted_backoff_deadline(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval = create_preview_scenario(db, "retryable")
        approval_id = approval.id
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert approval.next_attempt_at is not None
        before_attempts = execution.attempts
    queued = client.post(
        f"/approvals/{approval_id}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert queued.status_code == 303
    early = client.post(
        f"/approvals/{approval_id}/preview-run", data={"csrf_token": token}, follow_redirects=False
    )
    assert early.status_code == 409
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert approval.execution_status == "queued"
        assert execution.state == "retryable" and execution.attempts == before_attempts


def test_guided_demo_does_not_present_failed_triage_as_complete():
    from app.models import Case

    token = sign_in()
    started = client.post("/demo/start", data={"csrf_token": token}, follow_redirects=False)
    delivery_id = int(started.headers["location"].rsplit("/", 1)[1])
    with TestingSession() as db:
        delivery = db.get(Delivery, delivery_id)
        delivery.status = "processed"
        order = Order(
            shop_domain="demo.myshopify.com",
            external_id=delivery.payload["id"],
            order_number=delivery.payload["name"],
            email=delivery.payload["email"],
            payload=delivery.payload,
        )
        db.add(order)
        db.flush()
        create_approval(db, "exception", "order", order.id, "review_delayed_order", {})
        db.add(
            Case(
                message="Where is my order?",
                status="failed",
                request_key=f"guided-support:{delivery_id}",
                failure_detail="SimulatedFailure",
            )
        )
        db.commit()
    page = client.get(f"/demo/{delivery_id}")
    assert page.status_code == 200
    assert "Triage did not complete" in page.text
    assert "inspect the failure" in page.text


def test_preview_scenario_creation_starts_pending_then_applies_named_mock_outcome(monkeypatch):
    from app.preview_scenarios import execute_preview_approval, start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    with TestingSession() as db:
        approval = start_preview_scenario(db, "retryable", "operator")
        approval_id = approval.id
        assert approval.status == "pending" and approval.execution_status == "not_started"
        assert db.scalar(select(ActionExecution)) is None
        decide_approval(db, approval_id, "approved", "operator")
        execute_preview_approval(db, approval, "operator")
        assert approval.execution_status == "retryable"
        assert approval.attempts == 1
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{approval_id}"
                )
            ).state
            == "retryable"
        )


def test_preview_scenario_paginates_histories_without_hiding_current_state(monkeypatch):
    from app.preview_scenarios import (
        load_preview_scenario,
        preview_scenario_contains,
        start_preview_scenario,
    )
    from app.services import audit

    monkeypatch.setattr(settings, "preview_mode", True)
    with TestingSession() as db:
        first = start_preview_scenario(db, "ambiguous", "operator")
        original_id = first.id
        previous = first
        for revision in range(2, 22):
            previous.status = "superseded"
            replacement = create_approval(
                db,
                previous.kind,
                previous.subject_type,
                previous.subject_id,
                previous.proposed_action,
                previous.supporting_facts,
                revision=revision,
            )
            previous.replacement_approval_id = replacement.id
            previous = replacement
        current = previous
        decide_approval(db, current.id, "approved", "operator")
        execute_approved(db, current, mock_outcome="ambiguous")
        db.commit()
        for index in range(21):
            reconcile_approval_execution(
                db,
                current.id,
                "still_unknown",
                f"Follow-up evidence review {index} leaves the result uncertain.",
                "",
                f"operator-{index}",
                synthetic=True,
            )
        correlation_id = current.supporting_facts["correlation_id"]
        for index in range(101):
            audit(
                db,
                "case",
                current.subject_id,
                "preview_history_marker",
                "operator",
                details={"index": index},
                correlation_id=correlation_id,
            )
        db.commit()
        loaded = load_preview_scenario(
            db, original_id, reconciliation_page=2, revision_page=2, audit_page=2
        )
        assert loaded["approval_pages"] == 2 and loaded["approval_page"] == 2
        assert loaded["current"].id == current.id
        assert loaded["current"] in loaded["approvals"]
        assert loaded["reconciliation_pages"] == 2 and loaded["reconciliation_total"] == 21
        assert loaded["reconciliations"][current.id].revision == 21
        assert loaded["audit_pages"] == 2 and loaded["audit_page"] == 2
        assert len(loaded["events"]) == loaded["audit_total"] - 100
        assert any(event.event == "preview_history_marker" for event in loaded["events"])
        assert any(event.event == "approval_requested" for event in loaded["events"])
        assert preview_scenario_contains(db, original_id, "approval", current.id)


def test_stale_preview_run_explains_comparison_then_creates_pending_replacement(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval = start_preview_scenario(db, "stale", "operator")
        approval_id = approval.id
    scenario_page = client.get(f"/demo/scenarios/{approval_id}")
    assert "Compare the saved snapshot with current facts" in scenario_page.text
    assert "Evidence changed after this approval was created." in scenario_page.text
    approval_page = client.get(f"/approvals/{approval_id}?from_scenario={approval_id}")
    assert "Create replacement for current facts" in approval_page.text
    assert (
        "New synthetic customer information arrived after the approval snapshot."
        in approval_page.text
    )
    refreshed = client.post(
        f"/approvals/{approval_id}/refresh?from_scenario={approval_id}",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert refreshed.status_code == 303
    assert refreshed.headers["location"].startswith("/demo/scenarios/")
    with TestingSession() as db:
        original = db.get(Approval, approval_id)
        replacement = db.get(Approval, original.replacement_approval_id)
        assert original.status == "superseded"
        assert replacement.status == "pending" and replacement.execution_status == "not_started"
        assert replacement.evidence_hash != original.evidence_hash


def test_blocked_preview_scenario_requires_approval_and_never_executes(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval = start_preview_scenario(db, "blocked", "operator")
        assert approval.status == "pending"
        assert approval.proposed_action == "unsupported_demo_action"
        approval_id = approval.id
    approval_page = client.get(f"/approvals/{approval_id}?from_scenario={approval_id}")
    assert "Approve to demonstrate block" in approval_page.text
    assert "no action will run" in approval_page.text
    decision = client.post(
        f"/approvals/{approval_id}/decision?from_scenario={approval_id}",
        data={"csrf_token": token, "decision": "approved"},
        follow_redirects=False,
    )
    assert decision.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.execution_status == "invalid_action"
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval.id}"
            )
        )
        assert execution is None
    page = client.get(f"/demo/scenarios/{approval_id}")
    assert "Blocked · no mock adapter is registered" in page.text
    assert (
        "No execution was created because the action contract has no registered mock adapter."
        in page.text
    )


def test_preview_ambiguity_is_injected_once_across_replacement(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        original_id = start_preview_scenario(db, "ambiguous", "operator").id
    decision = {"csrf_token": token, "decision": "approved"}
    assert client.post(f"/approvals/{original_id}/decision", data=decision).status_code == 200
    with TestingSession() as db:
        assert db.get(Approval, original_id).execution_status == "ambiguous"
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "The synthetic ledger confirms no action was completed.",
            "PREVIEW-1",
            "operator",
            synthetic=True,
        )
        replacement_id = refresh_approval(db, original_id, "operator").id
    assert client.post(f"/approvals/{replacement_id}/decision", data=decision).status_code == 200
    with TestingSession() as db:
        assert db.get(Approval, replacement_id).execution_status == "succeeded"
        assert db.get(Approval, replacement_id).attempts == 1
        assert (
            db.scalar(
                select(ActionExecution).where(
                    ActionExecution.idempotency_key == f"approval:{original_id}"
                )
            ).state
            == "ambiguous"
        )
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "New synthetic evidence contradicts the earlier ledger review.",
            "PREVIEW-2",
            "operator",
            synthetic=True,
        )
    scenario_page = client.get(f"/demo/scenarios/{replacement_id}")
    assert "A related execution has unresolved evidence" in scenario_page.text
    assert f"/approvals/{original_id}?from_scenario={replacement_id}" in scenario_page.text
    assert "Related outcome needs review" in scenario_page.text
    assert "Related approval #" in scenario_page.text
    assert 'class="scenario-stage attention"' in scenario_page.text
    assert "Scenario complete · local mock succeeded" not in scenario_page.text
    listing = client.get("/demo")
    assert "A related approval has unresolved evidence" in listing.text
    assert f"review approval #{original_id}" in listing.text
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "A final synthetic review supports the completed conclusion.",
            "PREVIEW-3",
            "operator",
            synthetic=True,
        )
    resolved = client.get(f"/demo/scenarios/{replacement_id}")
    assert "A related execution is recorded as completed or still in progress" in resolved.text
    assert "Related outcome needs review" in resolved.text
    assert f"inspect approval #{original_id} before further action" in client.get("/demo").text


def test_preview_workspace_pages_saved_scenarios_and_links_journey_events(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    sign_in()
    with TestingSession() as db:
        ids = [start_preview_scenario(db, "success", "operator").id for _ in range(14)]
        unrelated = create_approval(db, "support", "case", 100, "send_reply", {})
        db.commit()

    first = client.get("/demo")
    assert first.status_code == 200
    assert "14 saved scenarios" in first.text
    assert f'href="/demo/scenarios/{unrelated.id}"' not in first.text
    assert "Five-minute reviewer path" in first.text
    assert f'href="/demo/scenarios/{ids[-1]}"' in first.text
    assert f'href="/demo/scenarios/{ids[0]}"' not in first.text
    assert 'href="?page=2"' in first.text

    older = client.get("/demo?page=2")
    assert older.status_code == 200
    assert f'href="/demo/scenarios/{ids[0]}"' in older.text
    assert 'href="?page=1"' in older.text

    journey = client.get(f"/demo/scenarios/{ids[0]}")
    assert journey.status_code == 200
    assert "Journey history" in journey.text
    assert "Customer request saved" in journey.text
    assert "Human review requested" in journey.text
    assert f"/approvals/{ids[0]}?from_scenario={ids[0]}" in journey.text
    assert "Saved event evidence" in journey.text


def test_confirmed_nonexecution_keeps_guided_outcome_open_until_fresh_approval(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    sign_in()
    with TestingSession() as db:
        approval_id = create_preview_scenario(db, "ambiguous", "operator").id
        reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "Synthetic ledger shows no completed action for this request.",
            "LEDGER-1",
            "operator",
            synthetic=True,
        )
    page = client.get(f"/demo/scenarios/{approval_id}")
    assert page.status_code == 200
    assert "Operator confirmed non-execution; the original attempt remains ambiguous" in page.text
    assert 'class="scenario-stage attention"' in page.text
    assert "Create a fresh pending approval" in page.text


def test_preview_exhaustion_requires_due_attempts_and_decision_replay_does_not_retry(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setattr(settings, "max_action_attempts", 3)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval_id = start_preview_scenario(db, "exhausted", "operator").id
    decision = {"csrf_token": token, "decision": "approved"}
    client.post(f"/approvals/{approval_id}/decision", data=decision)
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.execution_status == "retryable" and approval.attempts == 1
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
    client.post(f"/approvals/{approval_id}/decision", data=decision)
    with TestingSession() as db:
        assert db.get(Approval, approval_id).attempts == 1
    for expected_state, expected_attempts in (("retryable", 2), ("exhausted", 3)):
        response = client.post(
            f"/approvals/{approval_id}/preview-run",
            data={"csrf_token": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        with TestingSession() as db:
            approval = db.get(Approval, approval_id)
            assert (approval.execution_status, approval.attempts) == (
                expected_state,
                expected_attempts,
            )
            if expected_state == "retryable":
                assert (
                    client.post(
                        f"/approvals/{approval_id}/preview-run", data={"csrf_token": token}
                    ).status_code
                    == 409
                )
                approval.next_attempt_at = utcnow() - timedelta(seconds=1)
                db.commit()
    assert (
        client.post(
            f"/approvals/{approval_id}/retry", data={"csrf_token": token}, follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/approvals/{approval_id}/preview-run",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert (approval.execution_status, approval.attempts) == ("succeeded", 4)


def test_preview_exhaustion_retry_stops_when_source_evidence_changes(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval_id = start_preview_scenario(db, "exhausted", "operator").id
    client.post(
        f"/approvals/{approval_id}/decision", data={"csrf_token": token, "decision": "approved"}
    )
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.attempts == 1 and approval.execution_status == "retryable"
        db.get(Case, approval.subject_id).message = "The customer added new information."
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
    response = client.post(
        f"/approvals/{approval_id}/preview-run", data={"csrf_token": token}, follow_redirects=False
    )
    assert response.status_code == 303
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        assert approval.execution_status == "evidence_changed" and approval.attempts == 1
        execution = db.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_key == f"approval:{approval_id}"
            )
        )
        assert execution.attempts == 1 and execution.state == "retryable"


def test_preview_scenario_renders_waiting_and_due_backoff(monkeypatch):
    from app.preview_scenarios import start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    token = sign_in()
    with TestingSession() as db:
        approval_id = start_preview_scenario(db, "retryable", "operator").id
    response = client.post(
        f"/approvals/{approval_id}/decision?from_scenario={approval_id}",
        data={"csrf_token": token, "decision": "approved"},
    )
    assert response.status_code == 200 and "Waiting for backoff" in response.text
    assert "Run one due local mock attempt" not in response.text
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        approval.next_attempt_at = utcnow() - timedelta(seconds=1)
        db.commit()
    due = client.get(f"/demo/scenarios/{approval_id}")
    assert due.status_code == 200 and "Run one due local mock attempt" in due.text


def test_preview_scenario_list_uses_latest_reconciliation_after_long_history(monkeypatch):
    from app.preview_scenarios import create_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setitem(main.templates.env.globals, "preview_mode", True)
    sign_in()
    with TestingSession() as db:
        approval_id = create_preview_scenario(db, "ambiguous", "operator").id
        for index in range(51):
            reconcile_approval_execution(
                db,
                approval_id,
                "still_unknown",
                f"Synthetic review number {index} remains uncertain.",
                "",
                "operator",
                synthetic=True,
            )
        reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_completed",
            "A later ledger review confirms the action completed.",
            "LATEST-1",
            "operator",
            synthetic=True,
        )
    page = client.get("/demo")
    assert "The operator recorded completion. The original execution remains ambiguous" in page.text
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            approval_id,
            "confirmed_not_executed",
            "A further ledger review contradicts the previous conclusion.",
            "LATEST-2",
            "operator",
            synthetic=True,
        )
    page = client.get("/demo")
    assert "Conflicting evidence must be reviewed" in page.text


def test_action_recovery_filters_include_disputed_history_and_started_checkpoints():
    token = sign_in()
    original_id = make_ambiguous_approval(2601)
    with TestingSession() as db:
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_not_executed",
            "Synthetic review found no action.",
            "SYNTH-2601-A",
            "operator",
        )
        replacement = refresh_approval(db, original_id, "operator")
        replacement_id = replacement.id
        decide_approval(db, replacement_id, "approved", "operator")
        reconcile_approval_execution(
            db,
            original_id,
            "confirmed_completed",
            "Contradictory synthetic outcome evidence.",
            "SYNTH-2601-B",
            "operator",
        )
        execute_approved(db, db.get(Approval, replacement_id), durable=True)
        db.commit()
        assert db.get(Approval, replacement_id).execution_status == "blocked_prior_outcome"
        prepared = create_approval(
            db, "exception", "order", 2602, "review_delayed_order", {"order_number": "#2602"}
        )
        decide_approval(db, prepared.id, "approved", "operator")
        prepared_id = prepared.id
        db.add(
            ActionExecution(
                idempotency_key=f"approval:{prepared_id}",
                state="started",
                attempts=1,
                detail="Synthetic interrupted attempt",
            )
        )
        db.commit()

    uncertain = client.get("/queues/failures?status=uncertain")
    assert uncertain.status_code == 200
    assert f"/approvals/{original_id}?" in uncertain.text
    assert f"/approvals/{prepared_id}?" in uncertain.text
    assert ">disputed</span>" in uncertain.text and ">started</span>" in uncertain.text
    assert f"/approvals/{replacement_id}?" not in uncertain.text
    blocked = client.get("/queues/failures?status=blocked")
    assert f"/approvals/{replacement_id}?" in blocked.text
    assert f"/approvals/{original_id}?" not in blocked.text
    detail = client.get(f"/approvals/{replacement_id}?from_queue=failures&status=blocked")
    assert 'href="/queues/failures?status=blocked"' in detail.text
    retry = client.post(
        f"/approvals/{replacement_id}/retry", data={"csrf_token": token}, follow_redirects=False
    )
    assert retry.status_code == 409


def test_scheduled_manual_requeue_remains_visible_in_processing_queues():
    token = sign_in()
    with TestingSession() as db:
        deadline = utcnow() + timedelta(minutes=2)
        delivery = Delivery(
            webhook_id="requeue-filter",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            payload={},
            status="failed",
            attempts=1,
            next_attempt_at=deadline,
        )
        case = Case(
            message="Synthetic requeue", status="failed", attempts=1, next_attempt_at=deadline
        )
        db.add_all([delivery, case])
        db.commit()
        delivery_id, case_id = delivery.id, case.id
    for section, record_id, record_path in (
        ("deliveries", delivery_id, "deliveries"),
        ("cases", case_id, "cases"),
    ):
        result = client.post(
            f"/{record_path}/{record_id}/retry", data={"csrf_token": token}, follow_redirects=False
        )
        assert result.status_code == 303
        for status in ("recovery", "scheduled"):
            page = client.get(f"/queues/{section}?status={status}")
            assert f"/{record_path}/{record_id}?" in page.text
        assert (
            f"/{record_path}/{record_id}?"
            not in client.get(f"/queues/{section}?status=eligible").text
        )


def test_browser_conflicting_decision_reports_saved_state_without_second_action():
    token = sign_in()
    with TestingSession() as db:
        approval = create_approval(
            db, "exception", "order", 5901, "review_delayed_order", {"order_number": "#5901"}
        )
        approval_id = approval.id
        db.commit()
    path = f"/approvals/{approval_id}/decision?from_queue=approvals&status=pending"
    headers = {"Accept": "text/html"}
    rejected = {"csrf_token": token, "decision": "rejected"}
    assert (
        client.post(path, data=rejected, headers=headers, follow_redirects=False).status_code == 303
    )
    conflict = client.post(
        path,
        data={**rejected, "decision": "approved"},
        headers=headers,
        follow_redirects=False,
    )
    assert conflict.status_code == 409
    assert 'id="decision-error" tabindex="-1" data-focus-on-load' in conflict.text
    assert "Your decision was not saved" in conflict.text
    assert "Rejected by" in conflict.text
    assert 'href="/queues/approvals?status=pending"' in conflict.text
    assert (
        client.post(path, data=rejected, headers=headers, follow_redirects=False).status_code == 303
    )
    with TestingSession() as db:
        assert db.get(Approval, approval_id).status == "rejected"
        assert db.scalar(select(ActionExecution)) is None
        assert (
            db.scalar(
                select(func.count())
                .select_from(Audit)
                .where(
                    Audit.entity_type == "approval",
                    Audit.entity_id == approval_id,
                    Audit.event.in_(["approval_approved", "approval_rejected"]),
                )
            )
            == 1
        )


@pytest.mark.parametrize("path", ["/queues/orders", "/recovery"])
def test_queue_search_rejects_database_unsafe_text(path):
    sign_in()
    response = client.get(path, params={"q": "synthetic\x00private"})
    assert response.status_code == 422
    assert "synthetic" not in response.text


def test_record_navigation_drops_database_unsafe_search_context():
    from app.presentation import record_navigation

    suffix, back = record_navigation({"from_queue": "orders", "q": "invalid\x00text"}, "order")
    assert suffix == "?from_queue=orders"
    assert back == "/queues/orders"


def test_approval_journey_rejects_unrelated_audit_correlation_collisions(monkeypatch):
    from app.record_journey import load_record_journey

    monkeypatch.setattr(settings, "shopify_store_domain", "")
    sign_in()
    correlation = "synthetic-shared-correlation"
    with TestingSession() as db:
        order = Order(
            external_id="scope-order",
            order_number="#SCOPE-ORDER",
            email="scope@example.test",
            payload={},
        )
        unrelated_order = Order(
            external_id="other-order",
            order_number="#OTHER-ORDER",
            email="other@example.test",
            payload={},
        )
        db.add_all([order, unrelated_order])
        db.flush()
        case = Case(
            order_id=order.id,
            order_ref=order.order_number,
            customer_email=order.email,
            message="Synthetic inquiry",
        )
        unrelated_case = Case(message="Unrelated synthetic inquiry")
        db.add_all([case, unrelated_case])
        db.flush()
        approval = create_approval(
            db, "support", "case", case.id, "send_reply", {"correlation_id": correlation}
        )
        sibling = create_approval(
            db,
            "exception",
            "case",
            case.id,
            "review_refund_request",
            {"correlation_id": correlation},
        )
        unrelated = create_approval(
            db,
            "support",
            "case",
            unrelated_case.id,
            "send_reply",
            {"correlation_id": correlation},
        )
        order_approval = create_approval(
            db,
            "exception",
            "order",
            order.id,
            "review_delayed_order",
            {"correlation_id": correlation},
        )
        for kind, entity_id, marker in [
            ("order", order.id, "linked-order-marker"),
            ("case", case.id, "linked-case-marker"),
            ("approval", sibling.id, "sibling-approval-marker"),
            ("order", unrelated_order.id, "collision-other-order"),
            ("case", unrelated_case.id, "collision-other-case"),
            ("approval", unrelated.id, "collision-other-approval"),
            ("workflow", approval.id, "collision-other-workflow"),
            ("delivery", approval.id, "collision-other-delivery"),
        ]:
            audit(
                db,
                kind,
                entity_id,
                "synthetic_scope_marker",
                details={"marker": marker},
                correlation_id=correlation,
            )
        audit(
            db,
            "approval",
            approval.id,
            "synthetic_scope_marker",
            details={"marker": "own-history-marker"},
            correlation_id="previous-synthetic-correlation",
        )
        db.commit()
        approval_id = approval.id
        journey = load_record_journey(db, "approval", approval)
        markers = {
            row["event"].details["marker"]
            for row in journey["events"]
            if row["event"].event == "synthetic_scope_marker"
        }
        assert markers == {
            "linked-order-marker",
            "linked-case-marker",
            "sibling-approval-marker",
            "own-history-marker",
        }
        order_journey = load_record_journey(db, "approval", order_approval)
        assert {
            row["event"].details["marker"]
            for row in order_journey["events"]
            if row["event"].event == "synthetic_scope_marker"
        } == {"linked-order-marker"}

    page = client.get(f"/approvals/{approval_id}")
    assert page.status_code == 200
    assert "linked-case-marker" in page.text
    assert "own-history-marker" in page.text
    assert "collision-other-" not in page.text

    # A historical case FK no longer verifies the current order identity.
    with TestingSession() as db:
        approval = db.get(Approval, approval_id)
        case = db.get(Case, approval.subject_id)
        case.customer_email = "changed@example.test"
        db.commit()
        journey = load_record_journey(db, "approval", approval)
        assert all(
            row["event"].details.get("marker") != "linked-order-marker" for row in journey["events"]
        )
        assert any(
            row["event"].details.get("marker") == "own-history-marker" for row in journey["events"]
        )


def test_preview_journey_rejects_correlation_collision_without_losing_linked_history(monkeypatch):
    from app.preview_scenarios import load_preview_scenario, start_preview_scenario

    monkeypatch.setattr(settings, "preview_mode", True)
    with TestingSession() as db:
        first = start_preview_scenario(db, "success", "operator")
        other = start_preview_scenario(db, "success", "operator")
        audit(
            db,
            "case",
            other.subject_id,
            "synthetic_unrelated_marker",
            correlation_id=first.supporting_facts["correlation_id"],
        )
        db.commit()
        loaded = load_preview_scenario(db, first.id)
        events = {event.event for event in loaded["events"]}
        assert "preview_order_context_attached" in events
        assert "preview_scenario_created" in events
        assert "approval_requested" in events
        assert "synthetic_unrelated_marker" not in events
