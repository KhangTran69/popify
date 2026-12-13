"""Private, revision-bound manual observations; never an approval or certification."""

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
from pathlib import Path

from scripts.archive_custody import private_dir
from scripts.archive_lifecycle import custody_lock
from scripts.local_evidence import read_private_bytes
from scripts.pilot_capture import publish
from scripts.pilot_provenance import canonical, valid_binding
from scripts.pilot_value import parse_evidence

MAX_BYTES = 32_768
OUTCOMES = ("pass", "fail", "not_observed")
# Versioned, fixed review scope. Descriptions are instructions, not observations.
PROFILES = {
    "accessibility": {
        "keyboard_login": "Keyboard only: login, skip link, focus order and no keyboard trap.",
        "keyboard_admin": "Keyboard only: account table, changes, stale conflict and return focus.",
        "keyboard_support": "Keyboard only: inquiry, validation, separate draft and recovery.",
        "keyboard_review": "Keyboard only: review facts, approval decision and reconciliation.",
        "keyboard_history": "Keyboard only: delivery conflict filter, record and return navigation.",
        "screen_reader_login": "Screen reader: labels, password manager and accessible authentication.",
        "screen_reader_forms": "Screen reader: required fields, errors, summaries and correction focus.",
        "screen_reader_review": "Screen reader: approval facts, status, action purpose and uncertainty.",
        "screen_reader_operations": "Screen reader: landmarks, tables, alerts and recovery status.",
        "zoom_reflow": "Check 200% text zoom and 320 CSS pixel reflow in all managed journeys.",
        "text_spacing": "Apply WCAG text-spacing overrides without loss of content or function.",
        "text_contrast": "Check text contrast, including error, inactive-looking and status text.",
        "nontext_contrast": "Check meaningful controls, focus indicators and nontext contrast.",
        "focus_visibility": "Check focus visible and not entirely obscured at narrow viewports.",
        "target_size": "Check minimum target size or applicable spacing exceptions.",
        "status_messages": "Check accessible announcements and focus on successful and failed changes.",
        "remaining_criteria": "Independently review all other applicable WCAG 2.2 A/AA criteria.",
    },
    "shopify_dev_store": {
        "approved_synthetic_store": "Confirm approved development store and synthetic orders only.",
        "signed_create_update": "Observe actual signed create and update receipt persistence.",
        "signature_and_allowlist": "Observe rejected invalid signature, store and unsupported topic.",
        "duplicate_replay": "Observe stable delivery/event replay and exactly-once persisted facts.",
        "stale_and_equal_time": "Observe older and conflicting equal-time receipts preserve facts.",
        "newer_update": "Observe valid newer update and linked human-review freshness.",
        "field_validation": "Observe invalid field rejection without raw payload logging.",
        "queue_and_approval": "Measure actual acknowledgment and queue waits; verify mock-only approval.",
    },
    "provider_sandbox": {
        "scope_and_privilege": "Confirm independently authorized non-live sandbox and least privilege.",
        "stable_idempotency": "Observe provider-supported same-key replay without duplicate effect.",
        "definite_nonexecution": "Observe retry only after definite nonexecution and recorded backoff.",
        "ambiguous_submission": "Observe timeout with unknown effect remains blocked for reconciliation.",
        "conflicting_outcome": "Observe disputed evidence remains blocked and original audit retained.",
        "privacy": "Inspect safe diagnostics and absence of arbitrary provider/customer response text.",
        "no_live_effects": "Confirm no live financial, cancellation or customer-messaging effects.",
    },
    "host_loss": {
        "approved_isolated_target": "Confirm separate approved isolated recovery target; preserve originals.",
        "independent_offsite_copy": "Verify selected immutable offsite copy and catalog provenance.",
        "selected_recipient": "Verify actual selected key for base, WAL/history and stack components.",
        "restore_all_components": "Restore PostgreSQL, n8n and matching configuration on isolated target.",
        "identity_and_workflows": "Verify restored sessions revoked, grants, schema and scheduled mock work.",
        "recovery_objectives": "Retain independently measured RPO <=24h and RTO <=4h evidence.",
        "rollback_and_reconcile": "Retain originals and reconcile external state before any approved switch.",
    },
    "pilot_enrollment": {
        "approved_participation": "Confirm genuine approved participants and withdrawal procedure privately.",
        "privacy_policy": "Confirm approved data inventory, access, retention, deletion and incident policy.",
        "single_store_scope": "Inspect selected single-store aggregate and investigate scope conflicts.",
        "mock_only_access": "Verify approved role access and mock/read-only operation.",
        "measurement_protocol": "Select independently reviewed baseline/observed plan and error rubric.",
        "comparable_cohorts": "Confirm matching work mix, completeness and active-time observation method.",
        "support_and_escalation": "Confirm staffed support, incident ownership and independent escalation.",
    },
    "operational_handover": {
        "revision_and_review": "Verify exact candidate revision, CI, independent review and open findings.",
        "host_and_ingress": "Verify approved host, TLS, firewall, topology and rollback.",
        "receiver_and_escalation": "Exercise selected receiver receipt, failure and independent escalation.",
        "named_ownership": "Confirm assigned administrator, key custodian, on-call and backup ownership.",
        "recovery_evidence": "Review independent offsite and measured host-loss recovery evidence.",
        "maintenance_capacity": "Review observed costs, capacity, staffing and recurring maintenance.",
        "open_gate_decisions": "Record explicit decisions and unresolved external gates independently.",
    },
}


def digest(raw):
    return hashlib.sha256(b"popify-manual-observation-v1\0" + raw).hexdigest()


def read(path):
    raw = read_private_bytes(path, MAX_BYTES)
    return raw, parse_evidence(raw)


def validate_plan(plan):
    required = {"version", "plan_id", "revision", "scope", "profile", "cases"}
    if (
        not isinstance(plan, dict)
        or set(plan) != required
        or type(plan["version"]) is not int
        or plan["version"] != 1
        or not valid_binding(plan["plan_id"])
        or not isinstance(plan["revision"], str)
        or not re.fullmatch(r"[0-9a-f]{40}", plan["revision"])
        or plan["scope"] not in ("synthetic", "operator_supplied")
        or not isinstance(plan["profile"], str)
        or plan["profile"] not in PROFILES
        or plan["cases"] != list(PROFILES[plan["profile"]])
    ):
        raise ValueError("Invalid selected observation plan")
    return plan


def new_plan(profile, revision, scope):
    return validate_plan(
        {
            "version": 1,
            "plan_id": secrets.token_hex(32),
            "revision": revision,
            "scope": scope,
            "profile": profile,
            "cases": list(PROFILES[profile]),
        }
    )


def load_plan(root, path):
    if Path(path).parent.resolve() == root.resolve():
        raise ValueError("Selected plan must be outside capture directory")
    raw, plan = read(path)
    return validate_plan(plan), digest(raw)


def validate_state(state, plan, binding):
    if (
        not isinstance(state, dict)
        or set(state) != {"version", "plan_digest", "observations"}
        or type(state["version"]) is not int
        or state["version"] != 1
        or not valid_binding(state["plan_digest"])
        or not hmac.compare_digest(state["plan_digest"], binding)
        or not isinstance(state["observations"], dict)
        or not set(state["observations"]) <= set(plan["cases"])
        or any(value not in OUTCOMES for value in state["observations"].values())
    ):
        raise ValueError("Invalid or mismatched observation state")
    return state


def load_state(root, plan, binding, *, create=False):
    try:
        raw, state = read(root / "observations.json")
    except FileNotFoundError:
        if not create:
            raise
        raw = None
        state = {"version": 1, "plan_digest": binding, "observations": {}}
    return raw, validate_state(state, plan, binding)


def record(root, plan_file, case, outcome, *, confirmed=False):
    root = Path(root)
    with custody_lock(root):
        plan, binding = load_plan(root, plan_file)
        if plan["scope"] == "operator_supplied" and not confirmed:
            raise ValueError("Approved observation confirmation required")
        raw, state = load_state(root, plan, binding, create=True)
        if case not in plan["cases"] or outcome not in OUTCOMES or case in state["observations"]:
            raise ValueError("Unknown case, outcome or already recorded observation")
        state["observations"][case] = outcome
        if load_plan(root, plan_file) != (plan, binding):
            raise ValueError("Selected plan changed")
        publish(root / "observations.json", state, replace=raw is not None)


def report_for(plan, state, *, sealed=False):
    observations = state["observations"]
    missing = [case for case in plan["cases"] if case not in observations]
    failed = [case for case in plan["cases"] if observations.get(case) == "fail"]
    unobserved = [case for case in plan["cases"] if observations.get(case) == "not_observed"]
    return {
        "revision": plan["revision"],
        "profile": plan["profile"],
        "scope": plan["scope"],
        "expected_cases": len(plan["cases"]),
        "recorded_cases": len(observations),
        "missing_cases": missing,
        "failed_cases": failed,
        "not_observed_cases": unobserved,
        "record_complete": not missing,
        "all_reported_pass": not (missing or failed or unobserved),
        "selected_export_verified": sealed,
        "external_evidence_verified": False,
        "gate_decision": "not_evaluated",
    }


def seal(root, plan_file, output):
    root, output = Path(root), Path(output)
    private_dir(output.parent)
    if output.parent.resolve() == root.resolve():
        raise ValueError("Select seal outside capture directory")
    with custody_lock(root):
        plan, binding = load_plan(root, plan_file)
        raw, state = load_state(root, plan, binding)
        if not report_for(plan, state)["record_complete"]:
            raise ValueError("Record each planned case, including unobserved checks")
        if load_plan(root, plan_file) != (plan, binding):
            raise ValueError("Selected plan changed")
        publish(output, {"version": 1, "plan_digest": binding, "state_digest": digest(raw)})


def inspect(root, plan_file, seal_file=None):
    root = Path(root)
    with custody_lock(root):
        plan, binding = load_plan(root, plan_file)
        raw, state = load_state(root, plan, binding)
        if seal_file is not None:
            if Path(seal_file).parent.resolve() == root.resolve():
                raise ValueError("Select seal outside capture directory")
            _, selected = read(seal_file)
            expected = {"version": 1, "plan_digest": binding, "state_digest": digest(raw)}
            if canonical(selected) != canonical(expected):
                raise ValueError("Observation bytes differ from selected seal")
        report = report_for(plan, state, sealed=seal_file is not None)
        if seal_file is not None and not report["record_complete"]:
            raise ValueError("Sealed observation set is incomplete")
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    describe = sub.add_parser("describe")
    describe.add_argument("profile", choices=PROFILES)
    plan = sub.add_parser("plan")
    plan.add_argument("profile", choices=PROFILES)
    plan.add_argument("--revision", required=True)
    plan.add_argument("--scope", choices=("synthetic", "operator_supplied"), required=True)
    plan.add_argument("--output", type=Path, required=True)
    for command in ("record", "status", "seal", "verify"):
        item = sub.add_parser(command)
        item.add_argument("directory", type=Path)
        item.add_argument("--selected-plan", type=Path, required=True)
        if command == "record":
            item.add_argument("case")
            item.add_argument("outcome", choices=OUTCOMES)
            item.add_argument("--confirm-approved-observation", action="store_true")
        elif command == "seal":
            item.add_argument("--output", type=Path, required=True)
        elif command == "verify":
            item.add_argument("--selected-seal", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "describe":
            result = PROFILES[args.profile]
        elif args.command == "plan":
            private_dir(args.output.parent)
            publish(args.output, new_plan(args.profile, args.revision, args.scope))
            result = {"status": "plan_saved", "gate_decision": "not_evaluated"}
        elif args.command == "record":
            record(
                args.directory,
                args.selected_plan,
                args.case,
                args.outcome,
                confirmed=args.confirm_approved_observation,
            )
            result = {"status": "recorded", "gate_decision": "not_evaluated"}
        elif args.command == "seal":
            seal(args.directory, args.selected_plan, args.output)
            result = {"status": "sealed", "gate_decision": "not_evaluated"}
        else:
            result = inspect(
                args.directory, args.selected_plan, getattr(args, "selected_seal", None)
            )
    except (OSError, ValueError, KeyError, TypeError):
        print(json.dumps({"status": "invalid_or_unavailable", "gate_decision": "not_evaluated"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
