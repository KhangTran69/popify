import pathlib

from app import services

EXPECTED = {
    "ACTION_CONTRACTS",
    "ApprovalEvidenceStale",
    "SupportRequestKeyConflict",
    "approval_evidence_hash",
    "current_approval_evidence_hash",
    "parse_dt",
    "as_utc",
    "normalize_order",
    "audit",
    "process_delivery",
    "create_support_case",
    "classify",
    "create_approval",
    "create_approval_with_status",
    "current_approval_facts",
    "lock_approval_sources",
    "lock_approval_lifecycle",
    "subject_execution_keys",
    "prior_terminal_execution",
    "execution_reconciliation_history",
    "approval_freshness_differences",
    "approval_freshness_comparison",
    "replacement_approval_facts",
    "refresh_approval",
    "decide_approval",
    "retry_delay",
    "queue_approval_retry",
    "reconcile_approval_execution",
    "execute_approved",
    "queue_support",
    "process_support",
}


def test_public_surface_is_stable():
    assert set(services.__all__) == EXPECTED
    for name in EXPECTED:
        assert getattr(services, name) is not None


def test_service_modules_stay_bounded():
    root = pathlib.Path(services.__file__).parent
    sizes = {path.name: len(path.read_text().splitlines()) for path in root.glob("*.py")}
    assert sizes["__init__.py"] < 120
    assert max(size for name, size in sizes.items() if name != "__init__.py") < 700
