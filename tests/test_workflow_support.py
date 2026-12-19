"""Workflows: support triage, inquiry intake and LLM behaviour tests."""

import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import (
    ActionExecution,
    Approval,
    Audit,
    Case,
    Order,
    utcnow,
)
from app.services import (
    SupportRequestKeyConflict,
    create_support_case,
)
from tests.workflows_common import (  # noqa: F401 - shared engine, client and helpers
    TestingSession,
    clean_database,
    client,
    create_approval,
    engine,
    make_ambiguous_approval,
    run_due,
    sig,
    sign_in,
)


def test_support_draft_uses_known_facts_and_policy():
    with TestingSession() as db:
        db.add(
            Order(
                shop_domain="demo.myshopify.com",
                external_id="3",
                order_number="#3",
                email="x@example.test",
                currency="USD",
                total="50.00",
                fulfillment_status="unfulfilled",
                source_updated_at=utcnow(),
                created_at=utcnow(),
                payload={"demo": True},
            )
        )
        db.commit()
        case = create_support_case(db, "Where is my order?", "#3", "x@example.test")
        assert case.category == "order_status" and "$" not in case.draft
        assert "unfulfilled" in case.draft and case.status == "needs_review"
        assert (
            db.scalar(
                select(Approval).where(
                    Approval.subject_type == "case",
                    Approval.subject_id == case.id,
                    Approval.proposed_action == "send_reply",
                )
            )
            is not None
        )


def test_support_order_match_requires_reference_and_email():
    with TestingSession() as db:
        db.add(
            Order(
                shop_domain="demo.myshopify.com",
                external_id="8",
                order_number="#8",
                email="right@example.test",
                currency="USD",
                total="12",
                fulfillment_status="fulfilled",
                source_updated_at=utcnow(),
                created_at=utcnow(),
                payload={},
            )
        )
        db.commit()
        case = create_support_case(db, "Where is my order?", "#8", "wrong@example.test")
        assert case.order_id is None
        assert case.missing_info == "Verified order reference"


def test_configured_openai_response_uses_structured_triage_and_is_still_approval_gated(
    monkeypatch,
):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "category": "refund",
                                        "confidence": 72,
                                        "draft": "Thanks for reaching out.",
                                        "missing_info": "",
                                    }
                                ),
                            }
                        ],
                    }
                ],
            }

    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse()

    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", True)
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "mock_action_ambiguous", False)
    monkeypatch.setattr("app.integrations.httpx.post", fake_post)
    with TestingSession() as db:
        db.add(
            Order(
                shop_domain="demo.myshopify.com",
                external_id="9",
                order_number="#9",
                email="buyer@example.test",
                currency="USD",
                total="20.00",
                fulfillment_status="unfulfilled",
                source_updated_at=utcnow(),
                created_at=utcnow(),
                payload={},
            )
        )
        db.commit()
        case = create_support_case(db, "Please refund me", "#9", "buyer@example.test")
        assert calls and calls[0][0] == "https://api.openai.com/v1/responses"
        assert calls[0][1]["trust_env"] is False
        assert calls[0][1]["follow_redirects"] is False
        assert calls[0][1]["json"]["store"] is False
        assert "buyer@example.test" not in calls[0][1]["json"]["input"]
        assert "20.00" not in calls[0][1]["json"]["input"]
        assert (
            case.category == "refund"
            and "Refund requests are reviewed by an operator" in case.draft
            and "order" in case.draft.lower()
        )
        assert case.order_id is not None
        approvals = db.scalars(
            select(Approval).where(Approval.subject_type == "case", Approval.subject_id == case.id)
        ).all()
        assert {a.proposed_action for a in approvals} == {
            "send_reply",
            "review_refund_request",
        }
        assert all(a.status == "pending" and a.execution_status == "not_started" for a in approvals)


def test_form_queues_idempotently_and_n8n_triages():
    token = sign_in()
    fields = {
        "csrf_token": token,
        "request_key": "same-inquiry",
        "message": "Where is my order?",
        "order_ref": "unknown",
        "email": "x@example.test",
    }
    first = client.post("/support", data=fields, follow_redirects=False)
    assert first.status_code == 303
    again = client.post("/support", data=fields, follow_redirects=False)
    assert first.headers["location"] == again.headers["location"]
    conflicting = client.post(
        "/support",
        data={**fields, "message": "Please refund my order."},
        follow_redirects=False,
    )
    assert conflicting.status_code == 409
    with TestingSession() as db:
        from app.models import Case

        assert len(db.scalars(select(Case)).all()) == 1
        assert db.scalar(select(Case)).status == "queued"
        assert db.scalar(select(Approval)) is None
    assert client.post("/api/n8n/triage-next").status_code == 401
    response = client.post(
        "/api/n8n/triage-next", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
    )
    assert response.json()["status"] == "needs_review"
    assert "Verified order reference" in client.get(first.headers["location"]).text


def test_support_api_reuses_an_inquiry_without_an_order_reference():
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    payload = {"message": "A synthetic inquiry", "request_key": "no-order-reference"}
    first = client.post("/api/support", headers=headers, json={**payload, "order_ref": ""})
    assert first.status_code == 202

    replay = client.post("/api/support", headers=headers, json=payload)

    assert replay.status_code == 202
    assert replay.json() == first.json()


def test_triage_write_failure_records_a_retryable_attempt():
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    intake = client.post("/api/support", headers=headers, json={"message": "A synthetic inquiry"})
    assert intake.status_code == 202
    case_id = intake.json()["case_id"]
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_draft BEFORE UPDATE ON support_cases "
            "WHEN NEW.status = 'needs_review' "
            "BEGIN SELECT RAISE(ABORT, 'synthetic draft write failure'); END"
        )

    triage = client.post("/api/n8n/triage-next", headers=headers)

    assert triage.status_code == 200
    assert triage.json() == {"case_id": case_id, "status": "failed"}
    assert client.post("/api/n8n/triage-next", headers=headers).json() == {"status": "idle"}
    with TestingSession() as db:
        case = db.get(Case, case_id)
        assert case.attempts == 1
        assert case.failure_detail == "IntegrityError"
        assert case.next_attempt_at is not None
        assert db.scalar(select(Approval)) is None
        failure = db.scalar(select(Audit).where(Audit.event == "triage_failed"))
        assert failure.details == {"error_type": "IntegrityError"}


def test_triage_rollback_preserves_another_workers_committed_result(monkeypatch):
    from app import services

    prepare = services.create_support_case
    with TestingSession() as first, TestingSession() as second:
        case = services.queue_support(first, "A synthetic inquiry", None, None)
        case_id = case.id
        rollback = first.rollback

        def retry_after_rollback():
            rollback()
            services.process_support(second, second.get(Case, case_id))

        def fail_first_attempt(db, *args, **kwargs):
            if db is first:
                raise RuntimeError("synthetic failure")
            return prepare(db, *args, **kwargs)

        monkeypatch.setattr(first, "rollback", retry_after_rollback)
        monkeypatch.setattr(services.support, "create_support_case", fail_first_attempt)

        result = services.process_support(first, case)

        assert result.status == "needs_review"
        assert result.attempts == 1
        approval = first.scalar(select(Approval).where(Approval.subject_id == case_id))
        assert approval.supporting_facts["case_status"] == result.status


def test_support_request_key_conflict_in_service():
    from app.services import queue_support

    with TestingSession() as db:
        first = queue_support(db, "Where is my order?", "#X", "a@example.test", "request-1")
        again = queue_support(db, "Where is my order?", "#X", "A@example.test", "request-1")
        assert first.id == again.id
        with pytest.raises(SupportRequestKeyConflict):
            queue_support(db, "Refund me", "#X", "a@example.test", "request-1")


def test_llm_cannot_erase_required_missing_information(monkeypatch):
    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", True)
    monkeypatch.setattr(settings, "openai_api_key", "test")
    monkeypatch.setattr(
        "app.services.support.generate_support_content",
        lambda *args: ("damaged_item", 30, "Safe draft", ""),
    )
    with TestingSession() as db:
        case = create_support_case(db, "broken item", "unknown", "x@example.test")
        assert all(
            flag in case.missing_info
            for flag in [
                "Verified order reference",
                "Photo or item details",
                "Uncertain classification",
            ]
        )


def test_no_public_support_facts_or_demo_mutations():
    assert client.post("/api/support", json={"message": "Where is my order?"}).status_code == 401
    assert client.post("/api/demo/order", data={"csrf_token": "x"}).status_code == 401


@pytest.mark.parametrize(
    ("status", "output"),
    [
        ("incomplete", {}),
        ("completed", {"confidence": True}),
        ("completed", {"confidence": "90"}),
        ("completed", {"confidence": 101}),
        ("completed", {"missing_info": ["private synthetic fragment"]}),
        ("completed", {"missing_info": "invalid\x00text"}),
        ("completed", {"missing_info": "Contact private-synthetic@example.test"}),
        ("completed", {"missing_info": "Refund was already issued"}),
        ("completed", {"unexpected": "private synthetic fragment"}),
        ("completed", {"draft": "Refund already sent"}),
    ],
)
def test_invalid_provider_classification_falls_back_to_local_pending_review(
    monkeypatch, status, output
):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            result = {
                "category": "refund",
                "confidence": 90,
                "draft": "Thanks for reaching out.",
                "missing_info": "",
                **output,
            }
            return {
                "status": status,
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps(result)}],
                    }
                ],
            }

    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", True)
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-only")
    monkeypatch.setattr("app.integrations.httpx.post", lambda *args, **kwargs: FakeResponse())
    headers = {"X-N8N-Secret": settings.n8n_webhook_secret}
    queued = client.post(
        "/api/support",
        headers=headers,
        json={"message": "Where is my order?", "request_key": "synthetic-invalid-provider"},
    )
    assert queued.status_code == 202
    assert client.post("/api/n8n/triage-next", headers=headers).json()["status"] == "needs_review"
    with TestingSession() as db:
        case = db.get(Case, queued.json()["case_id"])
        assert case.category == "order_status" and case.attempts == 1
        assert case.missing_info == "Verified order reference"
        approvals = list(db.scalars(select(Approval)))
        assert len(approvals) == 1
        assert approvals[0].proposed_action == "send_reply"
        assert approvals[0].status == "pending"


def test_preview_support_never_invokes_optional_classifier(monkeypatch):
    monkeypatch.setattr(settings, "preview_mode", True)
    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", True)
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-only")
    calls = []

    def forbidden(*args):
        calls.append(args)
        raise AssertionError("Preview attempted optional classification")

    monkeypatch.setattr("app.services.support.generate_support_content", forbidden)
    with TestingSession() as db:
        case = create_support_case(db, "Where is my order?", None, None)
        assert case.category == "order_status" and case.status == "needs_review"
        assert not calls


def test_unapproved_external_classifier_uses_local_policy_and_refuses_direct_call(monkeypatch):
    from app.integrations import generate_support_content

    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", False)
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-only")
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("Unapproved external classification")

    monkeypatch.setattr("app.integrations.httpx.post", forbidden)
    with pytest.raises(PermissionError, match="not authorized"):
        generate_support_content("Synthetic inquiry", "Synthetic facts", settings.store_policies)
    with TestingSession() as db:
        case = create_support_case(db, "Where is my order?", None, None)
        assert case.category == "order_status" and case.status == "needs_review"
        assert db.scalar(select(Approval)).status == "pending"
    assert calls == []


def test_browser_inquiry_validation_preserves_safe_fields_and_request_identity():
    token = sign_in()
    headers = {"Accept": "text/html"}
    fields = {
        "csrf_token": token,
        "request_key": "synthetic-form-correction",
        "message": "   ",
        "order_ref": "#SYNTH-42",
        "email": "buyer@example.test",
    }
    error = client.post("/support", data=fields, headers=headers, follow_redirects=False)
    assert error.status_code == 422
    assert 'id="inquiry-errors" tabindex="-1" data-focus-on-load' in error.text
    assert 'href="#message"' in error.text
    assert 'aria-invalid="true" aria-describedby="message-error"' in error.text
    assert 'value="#SYNTH-42"' in error.text
    assert 'value="buyer@example.test"' in error.text
    assert 'value="synthetic-form-correction"' in error.text
    with TestingSession() as db:
        assert db.scalar(select(Case)) is None
    fields["message"] = "Where is my synthetic order?"
    first = client.post("/support", data=fields, headers=headers, follow_redirects=False)
    replay = client.post("/support", data=fields, headers=headers, follow_redirects=False)
    assert first.status_code == replay.status_code == 303
    assert first.headers["location"] == replay.headers["location"]
    conflict = client.post(
        "/support",
        data={**fields, "message": "Different synthetic inquiry <script>alert(1)</script>"},
        headers=headers,
        follow_redirects=False,
    )
    assert conflict.status_code == 409
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in conflict.text
    assert 'value="synthetic-form-correction"' in conflict.text
    assert "Open a blank inquiry" in conflict.text
    with TestingSession() as db:
        assert len(list(db.scalars(select(Case)))) == 1
    worker = client.post(
        "/api/n8n/triage-next", headers={"X-N8N-Secret": settings.n8n_webhook_secret}
    )
    assert worker.json()["status"] == "needs_review"
    with TestingSession() as db:
        approval = db.scalar(select(Approval))
        assert approval.status == "pending" and approval.execution_status == "not_started"


def test_signed_order_identity_change_requires_redacted_fresh_support_review(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    token = sign_in()
    worker = {"X-N8N-Secret": settings.n8n_webhook_secret}
    now = utcnow()
    original = {
        "id": "support-identity-order",
        "name": "#IDENTITY",
        "email": "original@example.test",
        "total_price": "12.34",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }

    def send(payload, key, topic):
        raw = json.dumps(payload).encode()
        result = client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": sig(raw),
                "X-Shopify-Webhook-Id": key,
                "X-Shopify-Shop-Domain": "demo.myshopify.com",
                "X-Shopify-Topic": topic,
            },
        )
        assert result.status_code == 202
        assert (
            client.post(
                f"/api/n8n/process-delivery/{result.json()['delivery_id']}", headers=worker
            ).json()["status"]
            == "processed"
        )

    send(original, "support-identity-create", "orders/create")
    response = client.post(
        "/support",
        data={
            "csrf_token": token,
            "request_key": "support-identity-case",
            "message": "Where is my order?",
            "order_ref": "#IDENTITY",
            "email": "original@example.test",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.post("/api/n8n/triage-next", headers=worker).json()["status"] == "needs_review"
    with TestingSession() as db:
        approval = db.scalar(select(Approval))
        approval_id = approval.id
        assert "12.34" in approval.supporting_facts["draft"]
    decision = {"csrf_token": token, "decision": "approved"}
    assert (
        client.post(
            f"/approvals/{approval_id}/decision", data=decision, follow_redirects=False
        ).status_code
        == 303
    )
    send(
        {
            **original,
            "email": "changed@example.test",
            "total_price": "98.76",
            "updated_at": (now + timedelta(seconds=1)).isoformat(),
        },
        "support-identity-update",
        "orders/updated",
    )
    assert client.post("/api/n8n/delayed-exceptions", headers=worker).status_code == 200
    with TestingSession() as db:
        assert db.get(Approval, approval_id).execution_status == "evidence_changed"
        assert db.scalar(select(ActionExecution)) is None
        case_id = db.scalar(select(Case.id))
        linked_order_id = db.scalar(select(Case.order_id))
    case_page = client.get(f"/cases/{case_id}").text
    approval_page = client.get(f"/approvals/{approval_id}").text
    queue_page = client.get("/queues/cases").text
    assert "Order match is no longer verified" in case_page and "Historical draft" in case_page
    assert "Order match is no longer verified" in approval_page
    assert "No longer verified" in queue_page
    for page in (case_page, approval_page):
        assert f'href="/orders/{linked_order_id}' not in page
        assert "98.76" not in page
    assert "12.34" in approval_page  # Preserve the reviewed historical snapshot.
    assert (
        client.post(
            f"/approvals/{approval_id}/refresh",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )
    with TestingSession() as db:
        replacement = db.get(Approval, db.get(Approval, approval_id).replacement_approval_id)
        assert replacement.status == "pending"
        assert replacement.supporting_facts["order_id"] is None
        assert replacement.supporting_facts["order_email"] is None
        assert "No matching order" in replacement.supporting_facts["draft"]
        assert "98.76" not in replacement.supporting_facts["draft"]
        assert db.scalar(select(Case)).order_id is None
        assert db.scalar(select(Audit).where(Audit.event == "support_order_link_invalidated"))
        replacement_id = replacement.id
    assert (
        client.post(
            f"/approvals/{replacement_id}/decision", data=decision, follow_redirects=False
        ).status_code
        == 303
    )
    assert client.post("/api/n8n/delayed-exceptions", headers=worker).status_code == 200
    with TestingSession() as db:
        execution = db.scalar(select(ActionExecution))
        assert execution.idempotency_key == f"approval:{replacement_id}"
        assert execution.state == "succeeded" and execution.attempts == 1


def test_classifier_fallback_logs_do_not_export_request_key(monkeypatch, caplog):
    from app.services import support

    marker = "synthetic-private-request-key"
    monkeypatch.setattr(support, "external_classifier_allowed", lambda: True)

    def unavailable(*args):
        raise RuntimeError("synthetic private diagnostic")

    monkeypatch.setattr(support, "generate_support_content", unavailable)
    with TestingSession() as db:
        case = support.queue_support(db, "Where is my order?", None, None, marker)
        case = support.process_support(db, case)
        assert case.status == "needs_review"
        assert case.correlation_id == marker
        assert (
            db.scalar(select(Audit).where(Audit.event == "draft_created")).correlation_id == marker
        )
    assert "llm_fallback" in caplog.text
    assert marker not in caplog.text and "synthetic private diagnostic" not in caplog.text


def test_prepare_separate_inquiry_is_nonmutating_replay_safe_and_explicit():
    token = sign_in()
    headers = {"Accept": "text/html"}
    original = {
        "csrf_token": token,
        "request_key": "synthetic-separate-conflict",
        "message": "Original synthetic inquiry",
        "email": "buyer@example.test",
        "order_ref": "#SYNTH-CONFLICT",
    }
    first = client.post("/support", data=original, headers=headers, follow_redirects=False)
    assert first.status_code == 303
    with TestingSession() as db:
        saved = db.scalar(select(Case))
        original_id = saved.id
        assert saved.message == original["message"]
    changed = {**original, "message": "A different synthetic inquiry"}
    conflict = client.post("/support", data=changed, headers=headers, follow_redirects=False)
    assert conflict.status_code == 409
    assert f'href="/cases/{original_id}"' in conflict.text
    assert "Prepare separate inquiry" in conflict.text
    prepared = client.post(
        "/support", data={**changed, "intent": "prepare_separate"}, headers=headers
    )
    repeated = client.post(
        "/support", data={**changed, "intent": "prepare_separate"}, headers=headers
    )
    assert prepared.status_code == repeated.status_code == 200
    key = re.search(r'name="request_key" value="([^"]+)"', prepared.text).group(1)
    assert key != original["request_key"]
    assert f'value="{key}"' in repeated.text
    assert "Separate inquiry prepared" in prepared.text
    assert changed["message"] in prepared.text
    assert original["message"] not in prepared.text
    with TestingSession() as db:
        assert len(list(db.scalars(select(Case)))) == 1
        assert len(list(db.scalars(select(Audit).where(Audit.event == "inquiry_queued")))) == 1
        assert db.scalar(select(Approval)) is None
    # Only an explicit queue submission can create a new case.
    followup = {**changed, "request_key": key, "intent": "queue"}
    saved = client.post("/support", data=followup, headers=headers, follow_redirects=False)
    replay = client.post("/support", data=followup, headers=headers, follow_redirects=False)
    assert saved.status_code == replay.status_code == 303
    assert saved.headers["location"] == replay.headers["location"]
    assert saved.headers["location"] != first.headers["location"]
    with TestingSession() as db:
        assert len(list(db.scalars(select(Case)))) == 2
        assert db.get(Case, original_id).message == original["message"]
        assert len(list(db.scalars(select(Audit).where(Audit.event == "inquiry_queued")))) == 2
        assert db.scalar(select(Approval)) is None


def test_prepare_separate_requires_actual_conflict_and_valid_csrf():
    token = sign_in()
    headers = {"Accept": "text/html"}
    fields = {
        "csrf_token": token,
        "request_key": "synthetic-no-conflict",
        "message": "Original synthetic inquiry",
        "intent": "prepare_separate",
    }
    denied = client.post("/support", data=fields, headers=headers)
    assert denied.status_code == 409
    with TestingSession() as db:
        assert db.scalar(select(Case)) is None
    first = client.post(
        "/support", data={**fields, "intent": "queue"}, headers=headers, follow_redirects=False
    )
    assert first.status_code == 303
    assert client.post("/support", data=fields, headers=headers).status_code == 409
    assert (
        client.post(
            "/support",
            data={**fields, "message": "Changed inquiry", "csrf_token": "invalid"},
            headers=headers,
        ).status_code
        == 403
    )
    with TestingSession() as db:
        assert len(list(db.scalars(select(Case)))) == 1


def test_external_classifier_accepts_only_generic_review_hint(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            result = {
                "category": "damaged_item",
                "confidence": 40,
                "draft": "Thanks for reaching out.",
                "missing_info": "Clarify item details",
            }
            return {
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps(result)}],
                    }
                ],
            }

    def fake_post(*args, **kwargs):
        schema = kwargs["json"]["text"]["format"]["schema"]
        assert schema["properties"]["missing_info"]["enum"] == [
            "",
            "Clarify requested outcome",
            "Clarify item details",
            "Clarify issue description",
        ]
        return FakeResponse()

    monkeypatch.setattr(settings, "llm_mode", "openai")
    monkeypatch.setattr(settings, "allow_external_ai", True)
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-only")
    monkeypatch.setattr("app.integrations.httpx.post", fake_post)
    with TestingSession() as db:
        case = create_support_case(db, "Synthetic broken item", None, None)
        assert case.category == "damaged_item" and case.status == "needs_review"
        assert case.missing_info == (
            "Verified order reference; Photo or item details; "
            "Uncertain classification — operator review required; Clarify item details"
        )
        approval = db.scalar(select(Approval))
        assert approval.status == "pending"
        assert approval.supporting_facts["missing_info"] == case.missing_info


def test_late_order_requires_explicit_verified_first_link_and_new_review(monkeypatch):
    monkeypatch.setattr(settings, "shopify_webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    token = sign_in()
    worker = {"X-N8N-Secret": settings.n8n_webhook_secret}
    with TestingSession() as db:
        case = create_support_case(db, "Where is my order?", "#LATE", "late@example.test")
        approval = db.scalar(select(Approval).where(Approval.subject_id == case.id))
        case_id, approval_id = case.id, approval.id
        assert case.order_id is None and approval.supporting_facts["order_id"] is None

    def send(key, payload):
        raw = json.dumps(payload).encode()
        response = client.post(
            "/webhooks/shopify/orders",
            content=raw,
            headers={
                "X-Shopify-Hmac-SHA256": sig(raw),
                "X-Shopify-Webhook-Id": key,
                "X-Shopify-Shop-Domain": "demo.myshopify.com",
                "X-Shopify-Topic": "orders/updated",
            },
        )
        assert response.status_code == 202
        assert (
            client.post(
                f"/api/n8n/process-delivery/{response.json()['delivery_id']}", headers=worker
            ).json()["status"]
            == "processed"
        )

    now = utcnow()
    send(
        "late-order-create",
        {
            "id": "late-order",
            "name": "#LATE",
            "email": "late@example.test",
            "total_price": "15.00",
            "updated_at": now.isoformat(),
        },
    )
    page = client.get(f"/approvals/{approval_id}")
    assert "Confirm order link and create pending review" in page.text
    observed = re.search(r'name="observed_order_link" value="([^"]+)"', page.text).group(1)
    with TestingSession() as db:
        assert db.get(Case, case_id).order_id is None
    send(
        "late-order-update",
        {
            "id": "late-order",
            "total_price": "16.00",
            "updated_at": (now + timedelta(seconds=1)).isoformat(),
        },
    )
    url = f"/approvals/{approval_id}/refresh"
    data = {"csrf_token": token, "observed_order_link": observed}
    assert client.post(url, data=data, follow_redirects=False).status_code == 409
    page = client.get(f"/approvals/{approval_id}")
    data["observed_order_link"] = re.search(
        r'name="observed_order_link" value="([^"]+)"', page.text
    ).group(1)
    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    assert client.post(url, data=data, follow_redirects=False).status_code == 303
    with TestingSession() as db:
        old = db.get(Approval, approval_id)
        replacement = db.get(Approval, old.replacement_approval_id)
        assert old.status == "superseded" and old.supporting_facts["order_id"] is None
        assert replacement.status == "pending" and replacement.attempts == 0
        assert replacement.supporting_facts["order_total"] == "USD 16.00"
        assert db.get(Case, case_id).order_id == replacement.supporting_facts["order_id"]
        assert db.scalar(select(ActionExecution)) is None
        assert (
            len(
                list(db.scalars(select(Audit).where(Audit.event == "support_order_link_confirmed")))
            )
            == 1
        )
        replacement_id = replacement.id
    assert (
        client.post(
            f"/approvals/{replacement_id}/decision",
            data={"csrf_token": token, "decision": "approved"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert client.post("/api/n8n/delayed-exceptions", headers=worker).status_code == 200
    with TestingSession() as db:
        execution = db.scalar(select(ActionExecution))
        assert execution.idempotency_key == f"approval:{replacement_id}"
        assert execution.state == "succeeded" and execution.attempts == 1
