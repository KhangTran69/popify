import contextlib
import hashlib
import json
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models import Approval, Audit, Case, Order, utcnow
from app.services.common import as_utc, audit
from app.store_scope import case_scope_allowed, selected_store


class ApprovalEvidenceStale(ValueError):
    def __init__(self, differences):
        self.differences = differences
        super().__init__("approval evidence is stale; review the current facts")


ACTION_CONTRACTS = {
    ("support", "case", "send_reply"),
    ("exception", "case", "review_refund_request"),
    ("exception", "case", "review_cancellation_request"),
    ("exception", "order", "review_delayed_order"),
}


def approval_evidence_hash(kind, subject_type, subject_id, action, facts):
    """Hash exactly what the operator is asked to approve."""
    evidence = {
        "kind": kind,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "proposed_action": action,
        "supporting_facts": facts or {},
    }
    encoded = json.dumps(
        evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def current_approval_evidence_hash(approval):
    return approval_evidence_hash(
        approval.kind,
        approval.subject_type,
        approval.subject_id,
        approval.proposed_action,
        approval.supporting_facts,
    )


def create_approval(db, kind, subject_type, subject_id, action, facts, revision=None):
    approval, _ = create_approval_with_status(
        db, kind, subject_type, subject_id, action, facts, revision
    )
    return approval


def create_approval_with_status(db, kind, subject_type, subject_id, action, facts, revision=None):
    """Return the persisted approval and whether this transaction inserted it."""
    existing_query = select(Approval).where(
        Approval.kind == kind,
        Approval.subject_type == subject_type,
        Approval.subject_id == subject_id,
        Approval.proposed_action == action,
    )
    if revision is None:
        existing = db.scalar(existing_query.order_by(Approval.revision.desc()).limit(1))
        if existing:
            return existing, False
        revision = 1
    approval = Approval(
        kind=kind,
        subject_type=subject_type,
        subject_id=subject_id,
        proposed_action=action,
        revision=revision,
        supporting_facts=dict(facts),
        evidence_hash=approval_evidence_hash(kind, subject_type, subject_id, action, facts),
    )
    try:
        with db.begin_nested():
            db.add(approval)
            db.flush()
    except IntegrityError:
        existing = db.scalar(existing_query.order_by(Approval.revision.desc()).limit(1))
        if existing:
            return existing, False
        raise
    audit(
        db,
        "approval",
        approval.id,
        "approval_requested",
        details={"action": action, "revision": revision},
        correlation_id=facts.get("correlation_id"),
    )
    return approval, True


def find_matching_order(db, order_ref, email, *, shop):
    """Return facts only for one exact reference and email in the selected shop."""
    if not order_ref or not email:
        return None
    matches = list(
        db.scalars(
            select(Order)
            .where(
                (Order.order_number == order_ref) | (Order.external_id == order_ref),
                func.lower(Order.email) == email.strip().lower(),
                Order.shop_domain == shop,
            )
            .execution_options(populate_existing=True)
            .limit(2)
        )
    )
    return matches[0] if len(matches) == 1 else None


def pending_order_link_candidate(db, approval):
    """Offer an explicit first link only for a pending, unlinked reply review."""
    if (
        approval.kind != "support"
        or approval.subject_type != "case"
        or approval.proposed_action != "send_reply"
        or approval.status != "pending"
        or approval.execution_status != "not_started"
        or approval.attempts != 0
        or approval.replacement_approval_id
        or (approval.supporting_facts or {}).get("order_id") is not None
    ):
        return None
    case = db.get(Case, approval.subject_id)
    if (
        case is None
        or case.order_id is not None
        or case.status != "needs_review"
        or not case_scope_allowed(db, case.id)
    ):
        return None
    previous_link = db.scalar(
        select(Audit.id)
        .where(
            Audit.entity_type == "case",
            Audit.entity_id == case.id,
            Audit.event.in_(("support_order_link_invalidated", "support_order_link_confirmed")),
        )
        .limit(1)
    )
    if previous_link is not None:
        return None
    order = find_matching_order(db, case.order_ref, case.customer_email, shop=selected_store())
    if order is None:
        return None
    facts = {
        "approval_hash": current_approval_evidence_hash(approval),
        "order_id": order.id,
        "shop_domain": order.shop_domain,
        "order_number": order.order_number,
        "order_email": order.email,
        "fulfillment_status": order.fulfillment_status,
        "financial_status": order.financial_status,
        "currency": order.currency,
        "total": order.total,
        "source_updated_at": as_utc(order.source_updated_at).isoformat(),
    }
    return order, approval_evidence_hash(
        approval.kind, approval.subject_type, approval.subject_id, approval.proposed_action, facts
    )


def verified_linked_order(db, case):
    """Revalidate an existing link; never silently attach a different order."""
    if not case.order_id:
        return None
    linked = db.get(Order, case.order_id)
    if linked is None or (
        settings.shopify_store_domain and linked.shop_domain != settings.shopify_store_domain
    ):
        return None
    match = find_matching_order(db, case.order_ref, case.customer_email, shop=linked.shop_domain)
    return match if match is not None and match.id == linked.id else None


def current_approval_facts(db, approval):
    """Build the current source facts relevant to this approval's action."""
    facts = approval.supporting_facts or {}
    if approval.subject_type == "case":
        case = db.get(Case, approval.subject_id)
        if not case or not case_scope_allowed(db, case.id):
            return None
        order = verified_linked_order(db, case)
        category = case.category
        policy = settings.store_policies.get(category)
        if not policy:
            return None
        return {
            "order_number": order.order_number if order else None,
            "order_id": order.id if order else None,
            "customer_email": case.customer_email,
            "case_order_ref": case.order_ref,
            "order_email": order.email if order else None,
            "customer_message": case.message,
            "policy": policy,
            "order_fulfillment_status": order.fulfillment_status if order else None,
            "order_financial_status": order.financial_status if order else None,
            "order_total": f"{order.currency} {order.total}" if order else None,
            "order_source_updated_at": order.source_updated_at.isoformat()
            if order and order.source_updated_at
            else None,
            "category": category,
            "confidence": case.confidence,
            "draft": case.draft,
            "missing_info": case.missing_info or "",
            "case_status": case.status,
            "correlation_id": case.correlation_id
            or facts.get("correlation_id")
            or f"case:{case.id}",
        }
    if approval.subject_type == "order" and approval.proposed_action == "review_delayed_order":
        order = db.get(Order, approval.subject_id)
        if not order or (
            settings.shopify_store_domain and order.shop_domain != settings.shopify_store_domain
        ):
            return None
        return {
            "order_number": order.order_number,
            "order_id": order.id,
            "hours_threshold": settings.order_delay_hours,
            "created_at": order.created_at.isoformat(),
            "order_fulfillment_status": order.fulfillment_status,
            "order_financial_status": order.financial_status,
            "order_total": f"{order.currency} {order.total}",
            "order_source_updated_at": order.source_updated_at.isoformat(),
            "correlation_id": facts.get("correlation_id") or f"order:{order.id}",
        }
    return None


def lock_approval_sources(db, approval):
    """Lock the facts an approval depends on until its decision/execution commits.

    Order ingestion and support triage use the same row locks when updating these
    records. This closes the read-check-act gap in PostgreSQL transactions.
    """
    if approval.subject_type == "case":
        case = db.scalar(
            select(Case)
            .where(Case.id == approval.subject_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if case and case.order_id:
            db.scalar(
                select(Order)
                .where(Order.id == case.order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
    elif approval.subject_type == "order":
        db.scalar(
            select(Order)
            .where(Order.id == approval.subject_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


def lock_approval_lifecycle(db, approval_id):
    """Lock every revision for one subject in a stable order.

    PostgreSQL's transaction advisory lock serializes creation and execution even
    when two callers begin with different approval rows. Flushing first prevents
    a refresh from discarding pending ORM changes via ``populate_existing``.
    """
    db.flush()
    candidate = db.get(Approval, approval_id)
    if not candidate:
        raise LookupError("approval not found")
    # One business subject owns the lifecycle even if an action is revised to a
    # different kind (for example, a reply approval becoming an exception review).
    identity = f"{candidate.subject_type}:{candidate.subject_id}"
    if db.get_bind().dialect.name == "postgresql":
        lock_key = int.from_bytes(
            hashlib.sha256(identity.encode()).digest()[:8], "big", signed=True
        )
        db.execute(text("select pg_advisory_xact_lock(:key)"), {"key": lock_key})
    revisions = db.scalars(
        select(Approval)
        .where(
            Approval.subject_type == candidate.subject_type,
            Approval.subject_id == candidate.subject_id,
        )
        .order_by(Approval.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    return next(item for item in revisions if item.id == approval_id)


def approval_freshness_differences(db, approval):
    """Compare the reviewed snapshot with both its hash and current source state."""
    snapshot = approval.supporting_facts or {}
    differences = []
    current_hash = current_approval_evidence_hash(approval)
    if approval.evidence_hash and approval.evidence_hash != current_hash:
        differences.append("The persisted approval snapshot no longer matches its evidence hash.")

    current = current_approval_facts(db, approval)
    if current is None:
        differences.append("The source order or support case is missing or no longer usable.")
        return differences

    if approval.subject_type == "case":
        case = db.get(Case, approval.subject_id)
        if case and case.order_id and current.get("order_id") is None:
            differences.append("The linked order no longer matches the verified inquiry identity.")
        required: tuple[str, ...] = (
            "order_number",
            "order_id",
            "customer_email",
            "case_order_ref",
            "order_email",
            "customer_message",
            "policy",
            "order_fulfillment_status",
            "order_financial_status",
            "order_total",
            "order_source_updated_at",
            "category",
            "confidence",
            "draft",
            "missing_info",
            "case_status",
        )
    else:
        required = (
            "order_number",
            "order_id",
            "hours_threshold",
            "created_at",
            "order_fulfillment_status",
            "order_financial_status",
            "order_total",
            "order_source_updated_at",
        )
    for field in required:
        if field not in snapshot:
            differences.append(f"The reviewed snapshot is missing {field.replace('_', ' ')}.")
        elif snapshot.get(field) != current.get(field):
            same_timestamp = False
            if field.endswith(("_at", "created_at")):
                with contextlib.suppress(TypeError, ValueError):
                    same_timestamp = as_utc(datetime.fromisoformat(snapshot[field])) == as_utc(
                        datetime.fromisoformat(current[field])
                    )
            if not same_timestamp:
                differences.append(f"{field.replace('_', ' ').capitalize()} changed since review.")

    if approval.subject_type == "case" and approval.proposed_action.startswith("review_"):
        expected_category = approval.proposed_action.removeprefix("review_").removesuffix(
            "_request"
        )
        if current.get("category") != expected_category:
            differences.append("The current inquiry no longer matches the approved exception type.")
    if approval.proposed_action == "review_delayed_order":
        order = db.get(Order, approval.subject_id)
        if order and (
            order.fulfillment_status != "unfulfilled"
            or as_utc(order.created_at) > utcnow() - timedelta(hours=settings.order_delay_hours)
        ):
            differences.append("The order no longer meets the current delayed-order rule.")
    if (
        approval.subject_type == "case"
        and approval.proposed_action == "send_reply"
        and approval.execution_status == "succeeded"
        and current.get("case_status") == "resolved_mock"
    ):
        differences = [
            difference
            for difference in differences
            if not difference.startswith("Case status changed")
        ]
    return list(dict.fromkeys(differences))


def approval_freshness_comparison(db, approval):
    """Return reviewable old/current values alongside the freshness reasons."""
    snapshot = approval.supporting_facts or {}
    current = current_approval_facts(db, approval) or {}
    differences = approval_freshness_differences(db, approval)
    comparisons = []
    fields = (
        (
            "order_number",
            "order_id",
            "customer_email",
            "case_order_ref",
            "order_email",
            "customer_message",
            "policy",
            "order_fulfillment_status",
            "order_financial_status",
            "order_total",
            "order_source_updated_at",
            "category",
            "confidence",
            "draft",
            "missing_info",
            "case_status",
        )
        if approval.subject_type == "case"
        else (
            "order_number",
            "order_id",
            "hours_threshold",
            "created_at",
            "order_fulfillment_status",
            "order_financial_status",
            "order_total",
            "order_source_updated_at",
        )
    )
    for field in fields:
        old = snapshot.get(field)
        new = current.get(field)
        same = old == new
        if same and field.endswith(("_at", "created_at")) and old and new:
            with contextlib.suppress(TypeError, ValueError):
                same = as_utc(datetime.fromisoformat(old)) == as_utc(datetime.fromisoformat(new))
        if field not in snapshot or (current and not same):
            title = field.replace("_", " ").capitalize()
            reason = next(
                (message for message in differences if message.lower().startswith(title.lower())),
                None,
            )
            comparisons.append(
                {
                    "field": title,
                    "reviewed": old if field in snapshot else "Not captured",
                    "current": new if current else "Source unavailable",
                    "reason": reason
                    or (
                        "Missing from the reviewed snapshot"
                        if field not in snapshot
                        else "Changed since review"
                    ),
                }
            )
    represented = {item["reason"] for item in comparisons}
    for message in differences:
        # Rule-level and snapshot-integrity changes are not ordinary source fields.
        if message not in represented:
            if message.startswith("The persisted approval snapshot"):
                comparisons.append(
                    {
                        "field": "Snapshot integrity",
                        "reviewed": approval.evidence_hash or "No hash",
                        "current": current_approval_evidence_hash(approval),
                        "reason": message,
                    }
                )
            elif "delay" in message.lower() or "rule" in message.lower():
                order = (
                    db.get(Order, approval.subject_id) if approval.subject_type == "order" else None
                )
                comparisons.append(
                    {
                        "field": "Current delay eligibility",
                        "reviewed": "Eligible when reviewed",
                        "current": f"{order.fulfillment_status}; created {order.created_at.isoformat()}"
                        if order
                        else "Not eligible or source unavailable",
                        "reason": message,
                    }
                )
            elif not comparisons:
                comparisons.append(
                    {
                        "field": "Source record",
                        "reviewed": "Captured approval facts",
                        "current": "Unavailable",
                        "reason": message,
                    }
                )
    return comparisons


def replacement_approval_facts(db, approval, actor):
    current = current_approval_facts(db, approval)
    if current is None:
        raise ValueError("The source record is missing; a replacement approval cannot be created.")
    facts = approval.supporting_facts or {}
    if approval.subject_type == "case":
        case = db.get(Case, approval.subject_id)
        order = verified_linked_order(db, case)
        if case.order_id and order is None:
            case.order = None
            case.order_id = None
            audit(
                db,
                "case",
                case.id,
                "support_order_link_invalidated",
                actor,
                correlation_id=case.correlation_id or facts.get("correlation_id"),
            )
        category = case.category
        if approval.kind == "exception":
            if category not in ("refund", "cancellation"):
                raise ValueError(
                    "The current inquiry no longer supports a refund or cancellation review."
                )
            action = f"review_{category}_request"
        else:
            action = "send_reply"
        policy = settings.store_policies[category]
        order_summary = (
            f"Order {order.order_number} is {order.fulfillment_status}; total {order.currency} {order.total}."
            if order
            else "No matching order was found."
        )
        opener = "Thanks for contacting us."
        draft = f"{opener} {order_summary} {policy}"
        required = []
        if not order:
            required.append("Verified order reference")
        if category == "damaged_item":
            required.append("Photo or item details")
        if case.confidence < 60:
            required.append("Uncertain classification — operator review required")
        missing = "; ".join(required)
        case.draft = draft
        case.missing_info = missing
        case.status = "needs_review"
        audit(
            db,
            "case",
            case.id,
            "support_draft_refreshed_for_approval",
            actor,
            details={"previous_approval_id": approval.id},
            correlation_id=case.correlation_id or facts.get("correlation_id"),
        )
        db.flush()
        current = current_approval_facts(db, approval)
        current["draft"] = draft
        current["missing_info"] = missing
    else:
        order = db.get(Order, approval.subject_id)
        if (
            approval.proposed_action != "review_delayed_order"
            or order.fulfillment_status != "unfulfilled"
            or as_utc(order.created_at) > utcnow() - timedelta(hours=settings.order_delay_hours)
        ):
            raise ValueError(
                "The order no longer meets the delayed-order rule; no replacement was created."
            )
        action = approval.proposed_action
    current["correlation_id"] = facts.get("correlation_id") or current.get("correlation_id")
    return action, current


def decide_approval(db, approval_id, decision, actor, on_approved=None, *, authorize_change=None):
    if decision not in ("approved", "rejected"):
        raise ValueError("invalid decision")
    approval = lock_approval_lifecycle(db, approval_id)
    if approval.status != "pending":
        return approval
    lock_approval_sources(db, approval)
    differences = approval_freshness_differences(db, approval)
    if authorize_change:
        authorize_change()
    if differences and decision == "approved":
        audit(
            db,
            "approval",
            approval.id,
            "approval_decision_blocked_stale_evidence",
            actor,
            details={"differences": differences},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
        db.commit()
        raise ApprovalEvidenceStale(differences)
    current_hash = current_approval_evidence_hash(approval)
    if not approval.evidence_hash:
        approval.evidence_hash = current_hash
        audit(
            db,
            "approval",
            approval.id,
            "legacy_evidence_sealed",
            actor,
            details={"evidence_hash": current_hash},
            correlation_id=approval.supporting_facts.get("correlation_id"),
        )
    approval.status = decision
    approval.actor = actor
    approval.decision_at = utcnow()
    audit(
        db,
        "approval",
        approval.id,
        f"approval_{decision}",
        actor,
        correlation_id=approval.supporting_facts.get("correlation_id"),
    )
    if decision == "approved":
        approval.execution_status = "queued"
        approval.next_attempt_at = utcnow()
        if on_approved:
            on_approved(db, approval, actor)
    db.commit()
    return approval
