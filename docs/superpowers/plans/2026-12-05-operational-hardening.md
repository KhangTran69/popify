# Operational Hardening in Five Hours — Implementation Plan

> **For agentic workers:** Execute one task per commit, in order. Keep the checkboxes current. Steps use `- [ ]` syntax. Run every command from the repository root with the local `.venv`.

**Goal:** Spend five focused hours closing the highest-value gaps left after the 0.2.0 refactor: one oversized service module, unmeasurable queue latency, an alert path with no rules, an untested migration ledger, and minute-scale intake latency.

**Architecture:** Six independently committable changes. The service split lands first because later metric and dispatch edits touch those modules. The queue histogram lands before the alert pack because the p95 rule depends on it. The dispatch notice is last and explicitly best-effort, so durable n8n polling is never at risk. Each task ends green on the full suite.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2.1, pytest, httpx, Prometheus text exposition, n8n.

**Spec:** `docs/ROADMAP_FOUNDATION.md` (remaining work) and `docs/OPERATIONS.md` (single-replica constraint and queue objectives). No separate design document exists; this plan is the design for the five-hour window.

## Global Constraints

- Python 3.12. Runtime dependencies stay exactly as pinned in `requirements.lock`; add no runtime dependency.
- `POPIFY_ENV=development .venv/bin/python -m pytest -q --cov` must pass at every commit.
- `.venv/bin/ruff check .` and `.venv/bin/mypy` must pass at every commit (mypy checks `app` only).
- Coverage floor is 84 percent (`[tool.coverage.report] fail_under = 84`); no task may lower it.
- Actions stay mock-only. No test or preview path may call a live commerce or messaging provider.
- n8n polling remains the durable path. Any push notification is advisory and must never roll back an enqueue or change a response.
- Single replica: process-local state is allowed but must be documented; do not add cross-replica assumptions.
- Do not edit, reorder, or rename existing migration files.
- Do not rename public routes or n8n webhook paths.
- Time boxes are hard stops. If a task overruns by more than ten minutes, commit only green work, note the remainder in the commit message, and move on.

## Out of Scope

- A live commerce or messaging provider adapter; the action path stays mock-only.
- Multi-replica coordination, leader election, or shared rate-limit state.
- PostgreSQL `LISTEN/NOTIFY` or replacing n8n polling with a queue consumer.
- Changes to the three bundled n8n workflow definitions.

## Review Focus

1. A `Delivery.received_at` or `Case.created_at` in the future after clock skew. The histogram must clamp the wait to zero instead of recording a negative sample.
2. Histogram bucket math and metric names. A non-cumulative bucket or a renamed series makes the p95 alert silently wrong rather than visibly broken.
3. n8n unreachable or slower than the dispatch timeout. Intake must still return 202 and the delivery or case must remain durable.
4. A burst of webhooks after a quiet period. Debounce must collapse the burst into one notice per workflow, not one POST per delivery.
5. A migration ledger that is a partial or reordered prefix. Startup and readiness must refuse rather than run with mismatched schema.

## Baseline (measured 2026-12-05)

| Measure | Value |
|---|---|
| Tests | 268 passed in roughly 23 seconds with coverage |
| Statement coverage | 86.58 percent, floor 84 |
| Ruff and mypy | clean |
| `app/services.py` | 1,337 lines, 594 statements, 87 percent coverage |
| Lowest coverage | `app/schema.py` 37 percent, `app/db.py` 69 percent, `app/main.py` 73 percent |
| Queue objective | p95 enqueue-to-start at or below 120 seconds in `docs/OPERATIONS.md`; unmeasurable from current metrics |
| Working tree | 0.2.0 refactor uncommitted: 13 modified and 12 untracked paths |

## File Structure

- `app/services/` package: `common.py` (time and audit primitives), `approvals.py` (approval lifecycle and evidence), `execution.py` (retry, reconciliation and mock execution), `support.py` (triage and inquiries), `intake.py` (order normalization and delivery processing), `__init__.py` (stable public surface only).
- `app/metrics.py`: add one histogram registry and `record_queue_wait`; keep rendering dependency-free.
- `deploy/observability/`: `prometheus.yml` (scrape config) and `alerts.yml` (three rules).
- `app/dispatch.py`: one best-effort wake-up notice, disabled by default.
- `tests/test_docs_links.py`, `test_services_surface.py`, `test_queue_metrics.py`, `test_observability_config.py`, `test_schema_ledger.py`, `test_dispatch.py`: one focused guard each.

## Time Budget

| Start | End | Task | Minutes |
|---|---|---|---|
| 0:00 | 0:25 | Task 0: land the pending refactor and repair its links | 25 |
| 0:25 | 1:25 | Task 1: split `app/services.py` | 60 |
| 1:25 | 2:15 | Task 2: measure queue wait | 50 |
| 2:15 | 2:50 | Task 3: define a Prometheus scrape and alert pack | 35 |
| 2:50 | 3:15 | Task 4: pin the migration ledger fail-closed behavior | 25 |
| 3:15 | 4:20 | Task 5: best-effort n8n wake-up dispatch | 65 |
| 4:20 | 4:35 | Task 6: final verification and changelog | 15 |
| 4:35 | 5:00 | Buffer and review | 25 |

---

### Task 0: Land the pending refactor and repair its links

**Files:**
- Modify: `README.md` (change-review map around lines 209-214)
- Create: `tests/test_docs_links.py`
- Commit: all currently modified and untracked paths from the 0.2.0 refactor, plus `CHANGELOG.md` and `docs/OPERATIONS.md`

**Interfaces:**
- Consumes: the working tree as left by the 0.2.0 refactor.
- Produces: a clean tree with three reviewable commits and a guard that fails when a relative README link points at a deleted file.

- [ ] **Step 1: Confirm the tree still holds the refactor**

Run: `git status --short`
Expected: the 0.2.0 modified and untracked files are present. If the tree is already clean, skip to Step 5.

- [ ] **Step 2: Verify the refactor is green before committing it**

Run:

```bash
POPIFY_ENV=development .venv/bin/python -m pytest -q --cov
.venv/bin/ruff check .
.venv/bin/mypy
python -m scripts.validate_workflows
python -m scripts.validate_workflow_contract
```

Expected: all pass, coverage at or above 86 percent, both validators print PASS.

- [ ] **Step 3: Commit the application and test refactor**

```bash
git add app tests scripts/validate_workflow_contract.py
git commit -m "refactor: modularize routes and workflow tests, add metrics"
```

- [ ] **Step 4: Commit the CI and tooling gates**

```bash
git add .github .gitignore pyproject.toml requirements-test.lock requirements-lint.lock
git commit -m "ci: gate lint, types, coverage and dependency audit"
```

- [ ] **Step 5: Write the failing link test**

Create `tests/test_docs_links.py`:

```python
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_readme_relative_links_point_at_existing_files():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = []
    for part in text.split("](")[1:]:
        target = part.split(")")[0].split(" ")[0]
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path = target.split("#", 1)[0]
        if path and not (ROOT / path).exists():
            missing.append(target)
    assert missing == []
```

- [ ] **Step 6: Run it and confirm it fails on the split test file**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_docs_links.py`
Expected: FAIL, with several `tests/test_workflows.py#L...` entries in the assertion diff.

- [ ] **Step 7: Rewrite the change-review map**

In `README.md` rows 209-212, drop every `#L...` anchor and retarget each link to the file that now owns the behavior:

| Link text | New target |
|---|---|
| Decision route | `app/routes/console.py` |
| `decide_approval` and `execute_approved` | `app/services.py` (Task 1 retargets this) |
| Adapter contract | `app/action_provider.py` |
| Idempotent decision/retry | `tests/test_workflow_approvals.py` |
| Adapter receives reviewed action and stable key | `tests/test_workflow_approvals.py` |
| Pending approval stays gated | `tests/test_workflow_approvals.py` |
| Execution uses reviewed evidence | `tests/test_workflow_approvals.py` |
| Refresh route, reconciliation route, recovery workspace, approval retry route | `app/routes/console.py` |
| `reconcile_approval_execution` and freshness checks | `app/services.py` (Task 1 retargets this) |
| Recovery categories stay separate | `tests/test_workflow_recovery.py` |
| Blind retry is blocked | `tests/test_workflow_recovery.py` |
| Operator assertions preserve the original execution | `tests/test_workflow_recovery.py` |
| Later evidence appends to history | `tests/test_workflow_recovery.py` |
| Conflicting evidence is visible | `tests/test_workflow_recovery.py` |
| Exhausted action requires authenticated recovery | `tests/test_workflow_approvals.py` |
| Uncertain work is prioritized | `tests/test_workflow_console.py` |
| Preview approval remains local | `tests/test_workflow_approvals.py` |
| Preview HTTP smoke | `tests/test_preview_http.py` |

Replace the sentence under the table with: "Workflow tests are split by lifecycle stage (`test_workflow_intake`, `test_workflow_support`, `test_workflow_approvals`, `test_workflow_recovery`, `test_workflow_console`); the links above point to the relevant file."

- [ ] **Step 8: Run the link test again**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_docs_links.py`
Expected: PASS.

- [ ] **Step 9: Commit the documentation truth-up**

```bash
git add README.md tests/test_docs_links.py CHANGELOG.md docs/OPERATIONS.md docs/superpowers/plans/2026-12-05-operational-hardening.md
git commit -m "docs: guard relative links and update the change-review map"
```

- [ ] **Step 10: Confirm a clean tree**

Run: `git status --short`
Expected: no output. Run `git log --oneline -3` and confirm the application, CI and documentation commits.

---

### Task 1: Split `app/services.py` behind a stable surface

**Files:**
- Create: `app/services/__init__.py`, `app/services/common.py`, `app/services/approvals.py`, `app/services/execution.py`, `app/services/support.py`, `app/services/intake.py`
- Delete: `app/services.py` (moved with `git mv`)
- Create: `tests/test_services_surface.py`
- Modify: `README.md` (two `app/services.py` links)

**Interfaces:**
- Consumes: the public names currently defined by `app/services.py` and imported by `app/` and `tests/`.
- Produces: `app.services.__all__` containing exactly these 31 names:

```text
ACTION_CONTRACTS, ApprovalEvidenceStale, SupportRequestKeyConflict,
approval_evidence_hash, current_approval_evidence_hash, parse_dt, as_utc,
normalize_order, audit, process_delivery, create_support_case, classify,
create_approval, create_approval_with_status, current_approval_facts,
lock_approval_sources, lock_approval_lifecycle, subject_execution_keys,
prior_terminal_execution, execution_reconciliation_history,
approval_freshness_differences, approval_freshness_comparison,
replacement_approval_facts, refresh_approval, decide_approval, retry_delay,
queue_approval_retry, reconcile_approval_execution, execute_approved,
queue_support, process_support
```

Module allocation (move functions verbatim, with the imports each one uses):

| Module | Names |
|---|---|
| `common.py` | `parse_dt`, `as_utc`, `audit` |
| `approvals.py` | `ApprovalEvidenceStale`, `ACTION_CONTRACTS`, `approval_evidence_hash`, `current_approval_evidence_hash`, `create_approval`, `create_approval_with_status`, `current_approval_facts`, `lock_approval_sources`, `lock_approval_lifecycle`, `approval_freshness_differences`, `approval_freshness_comparison`, `replacement_approval_facts`, `decide_approval` |
| `execution.py` | `subject_execution_keys`, `prior_terminal_execution`, `execution_reconciliation_history`, `retry_delay`, `queue_approval_retry`, `reconcile_approval_execution`, `execute_approved`, `refresh_approval` |
| `support.py` | `SupportRequestKeyConflict`, `classify`, `create_support_case`, `queue_support`, `_same_support_request`, `process_support` |
| `intake.py` | `normalize_order`, `process_delivery` |

Import direction is one-way: `common` <- `approvals` <- `execution` <- `support` <- `intake`. Modules import siblings directly, for example `from app.services.common import audit`; no module imports `app.services`. `__init__.py` imports and re-exports only. `refresh_approval` lives in `execution.py` because it calls `prior_terminal_execution`; keeping it in `approvals.py` would create a cycle.

Moving functions changes module globals. The split must retarget the two support-test monkeypatches in `tests/test_workflow_support.py` (line 256 to `services.support.create_support_case`, line 287 to `app.services.support.generate_support_content`); both tests keep their original assertions and intent.

- [ ] **Step 1: Write the failing surface test**

Create `tests/test_services_surface.py` using the 31-name set from the Interfaces block:

```python
import pathlib

import app.services as services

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
```

- [ ] **Step 2: Run it and confirm the module has no surface yet**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_services_surface.py`
Expected: FAIL with `AttributeError: module app.services has no attribute __all__`.

- [ ] **Step 3: Turn the module into a package**

```bash
mkdir -p app/services
git mv app/services.py app/services/__init__.py
```

- [ ] **Step 4: Extract `common.py`**

Create `app/services/common.py` with `parse_dt`, `as_utc` and `audit` plus their imports. Remove those definitions from `__init__.py` and add `from app.services.common import as_utc, audit, parse_dt` near the top. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_operational_readiness.py -x`; expected PASS.

- [ ] **Step 5: Extract `approvals.py`**

Create the file with the approval names from the allocation table. Import `audit` and the time helpers from `app.services.common`. Remove the definitions from `__init__.py`, import the names back, and run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_workflow_approvals.py -x`; expected PASS.

- [ ] **Step 6: Extract `execution.py`**

Move the execution names. Import approval helpers from `app.services.approvals` and audit/time helpers from `app.services.common`. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_workflow_recovery.py -x`; expected PASS.

- [ ] **Step 7: Extract `support.py`**

Move the support names. Import approval creation from `app.services.approvals` and `retry_delay` from `app.services.execution`. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_workflow_support.py -x`; expected PASS.

- [ ] **Step 8: Extract `intake.py`**

Move `normalize_order` and `process_delivery`. Import audit/time helpers from `app.services.common`. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_workflow_intake.py -x`; expected PASS.

- [ ] **Step 9: Add the explicit public surface**

In `app/services/__init__.py`, add the `__all__` list with the 31 names and no function bodies. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_services_surface.py`; expected PASS.

- [ ] **Step 10: Run the full gates**

Run:

```bash
POPIFY_ENV=development .venv/bin/python -m pytest -q --cov
.venv/bin/ruff check .
.venv/bin/mypy
```

Expected: all pass and coverage does not fall below 86 percent.

- [ ] **Step 11: Retarget the README service links and re-run the link guard**

Change the two `app/services.py` links in the change-review map to `app/services/approvals.py` and `app/services/execution.py` as appropriate. Run `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_docs_links.py`; expected PASS.

- [ ] **Step 12: Commit**

```bash
git add app/services README.md tests/test_services_surface.py
git commit -m "refactor: split services into domain modules with a stable surface"
```

---

### Task 2: Measure queue wait

**Files:**
- Modify: `app/metrics.py`
- Modify: `app/services/intake.py`, `app/services/support.py`
- Modify: `tests/test_metrics_and_logging.py`
- Create: `tests/test_queue_metrics.py`

**Interfaces:**
- Consumes: `utcnow` from `app.models`, `as_utc` from `app.services.common`, and the worker entry points `process_delivery` and `process_support`.
- Produces: `record_queue_wait(kind: str, seconds: float) -> None`. It clamps negative observations to zero and renders a Prometheus histogram named `commerceops_queue_wait_seconds` with `kind` as the only label. Record only the first attempt: a retry's elapsed time includes deliberate backoff and must not be reported as normal queue wait.

- [ ] **Step 1: Write the failing histogram test**

Add to `tests/test_metrics_and_logging.py`:

```python
def test_queue_wait_histogram_is_cumulative():
    from app.metrics import record_queue_wait, render

    record_queue_wait("hist-test", 0.5)
    record_queue_wait("hist-test", 200)
    body = render()
    assert "# TYPE commerceops_queue_wait_seconds histogram" in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="hist-test",le="1"} 1' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="hist-test",le="120"} 1' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="hist-test",le="300"} 2' in body
    assert 'commerceops_queue_wait_seconds_bucket{kind="hist-test",le="+Inf"} 2' in body
    assert 'commerceops_queue_wait_seconds_sum{kind="hist-test"} 200.5' in body
    assert 'commerceops_queue_wait_seconds_count{kind="hist-test"} 2' in body


def test_queue_wait_clamps_clock_skew_to_zero():
    from app.metrics import record_queue_wait, render

    record_queue_wait("clock-skew-test", -5)
    body = render()
    assert 'commerceops_queue_wait_seconds_bucket{kind="clock-skew-test",le="1"} 1' in body
    assert 'commerceops_queue_wait_seconds_sum{kind="clock-skew-test"} 0' in body
```

- [ ] **Step 2: Run it and confirm the function is missing**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_metrics_and_logging.py -k queue_wait`
Expected: FAIL with `ImportError` or `AttributeError` for `record_queue_wait`.

- [ ] **Step 3: Implement the histogram registry and renderer**

In `app/metrics.py`, add `QUEUE_WAIT_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600)` and module-level dicts for bucket counts, sums and counts, all guarded by the existing `_lock`. In `record_queue_wait`, clamp `seconds = max(0.0, seconds)`, increment every bucket whose bound is at least `seconds`, then add to the sum and count. In `render`, emit the type line once, then per kind the cumulative buckets in ascending order, `le="+Inf"` equal to the count, `_sum`, and `_count`. Format values with `f"{value:g}"` so integral values render as `2`, not `2.0`.

- [ ] **Step 4: Run the histogram test**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_metrics_and_logging.py -k queue_wait`
Expected: PASS.

- [ ] **Step 5: Write the failing wiring tests**

Create `tests/test_queue_metrics.py`:

```python
from datetime import timedelta

from workflows_common import TestingSession

from app.models import Case, Delivery, utcnow
from app.services import process_delivery, process_support


def test_process_delivery_records_orders_queue_wait(monkeypatch):
    from app.services import intake

    seen = []
    monkeypatch.setattr(
        intake, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="queue-wait-orders",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            status="received",
            received_at=utcnow() - timedelta(seconds=90),
            payload={
                "id": 9901,
                "name": "#Q1",
                "email": "q@example.test",
                "updated_at": utcnow().isoformat(),
            },
        )
        db.add(delivery)
        db.commit()
        process_delivery(db, delivery.id)
    assert seen and seen[0][0] == "orders"
    assert 85 <= seen[0][1] <= 95


def test_process_support_records_support_queue_wait(monkeypatch):
    from app.services import support as support_services

    seen = []
    monkeypatch.setattr(
        support_services, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        case = Case(
            message="Where is my order?",
            status="queued",
            created_at=utcnow() - timedelta(seconds=90),
        )
        db.add(case)
        db.commit()
        monkeypatch.setattr(support_services, "create_support_case", lambda *args, **kwargs: case)
        support_services.process_support(db, case)
    assert seen and seen[0][0] == "support"
    assert 85 <= seen[0][1] <= 95


def test_retry_does_not_record_orders_queue_wait(monkeypatch):
    from app.services import intake

    seen = []
    monkeypatch.setattr(
        intake, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        delivery = Delivery(
            webhook_id="queue-wait-retry",
            topic="orders/create",
            shop_domain="demo.myshopify.com",
            status="failed",
            attempts=1,
            received_at=utcnow() - timedelta(seconds=900),
            payload={
                "id": 9902,
                "name": "#Q2",
                "email": "q@example.test",
                "updated_at": utcnow().isoformat(),
            },
        )
        db.add(delivery)
        db.commit()
        process_delivery(db, delivery.id)
    assert seen == []


def test_retry_does_not_record_support_queue_wait(monkeypatch):
    from app.services import support as support_services

    seen = []
    monkeypatch.setattr(
        support_services, "record_queue_wait", lambda kind, seconds: seen.append((kind, seconds))
    )
    with TestingSession() as db:
        case = Case(
            message="Where is my order?",
            status="queued",
            attempts=1,
            created_at=utcnow() - timedelta(seconds=900),
        )
        db.add(case)
        db.commit()
        monkeypatch.setattr(support_services, "create_support_case", lambda *args, **kwargs: case)
        support_services.process_support(db, case)
    assert seen == []
```

- [ ] **Step 6: Run them and confirm the wiring is absent**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_queue_metrics.py`
Expected: FAIL with `AttributeError: module app.services.intake has no attribute record_queue_wait` or an empty `seen` list.

- [ ] **Step 7: Record the observation at both worker entry points**

In `process_delivery`, after the deferral check and before incrementing `delivery.attempts`, call `record_queue_wait("orders", max(0.0, (utcnow() - as_utc(delivery.received_at)).total_seconds()))` only when `delivery.attempts == 0` and `delivery.received_at` is not `None`. In `process_support`, do the same for `case.created_at` with kind `support` only when `case.attempts == 0` and `case.created_at` is not `None`, before incrementing attempts. Import `record_queue_wait` into each module.

- [ ] **Step 8: Run the wiring tests and the full suite**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_queue_metrics.py tests/test_metrics_and_logging.py`
Expected: PASS. Then run `POPIFY_ENV=development .venv/bin/python -m pytest -q --cov`; expected all pass.

- [ ] **Step 9: Commit**

```bash
git add app/metrics.py app/services tests/test_metrics_and_logging.py tests/test_queue_metrics.py
git commit -m "feat: record queue wait as a Prometheus histogram"
```

---

### Task 3: Define a Prometheus scrape and alert pack

**Files:**
- Create: `deploy/observability/prometheus.yml`, `deploy/observability/alerts.yml`
- Create: `tests/test_observability_config.py`
- Modify: `docs/OPERATIONS.md`

**Interfaces:**
- Consumes: the series produced by `app.metrics.render()` after Task 2.
- Produces: a scrape job named `popify-api` targeting `api:8000` every 15 seconds, and three rules that reference only series the application emits.

- [ ] **Step 1: Write the failing observability contract test**

Create `tests/test_observability_config.py`:

```python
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
    emitted = {
        line.split("{")[0].split(" ")[0]
        for line in render().splitlines()
        if line and not line.startswith("#")
    }
    referenced = set()
    for rule in _rules():
        referenced.update(re.findall(r"commerceops_[a-z_]+", rule["expr"]))
    assert referenced <= emitted
```

The committed test strengthens this contract beyond the snippet: it compares each rule to its exact `expr`, `for` and severity, and ties the `PopifyApiDown` job label to the scrape `job_name`. That prevents a substring or name-only match from green-lighting a broken expression.

- [ ] **Step 2: Run it and confirm the config files are missing**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_observability_config.py`
Expected: FAIL with `FileNotFoundError` for `deploy/observability/alerts.yml`.

- [ ] **Step 3: Write the scrape config**

`deploy/observability/prometheus.yml`: global `scrape_interval: 15s`; one job `popify-api` with `metrics_path: /metrics` and static target `api:8000`; top-level `rule_files: [alerts.yml]` so the rules load. Add a comment that the target is the private compose service name and that `/metrics` must not be exposed through the public webhook ingress.

- [ ] **Step 4: Write the alert rules**

`deploy/observability/alerts.yml`: one group with three rules. Every rule has `alert`, `expr`, `for`, `labels.severity` and `annotations.summary`.

| Alert | Expression | For | Severity |
|---|---|---|---|
| `PopifyApiDown` | `up{job="popify-api"} == 0` | 2m | critical |
| `PopifyHttp5xxRatioHigh` | `sum(rate(commerceops_http_requests_total{status=~"5.."}[5m])) / sum(rate(commerceops_http_requests_total[5m])) > 0.05` | 10m | warning |
| `PopifyQueueWaitP95High` | `histogram_quantile(0.95, sum(rate(commerceops_queue_wait_seconds_bucket[10m])) by (le, kind)) > 120` | 10m | critical |

Use the emitted names exactly: `commerceops_http_requests_total` with a `status` label for the ratio, and `commerceops_queue_wait_seconds_bucket` for the histogram.

- [ ] **Step 5: Run the contract test**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_observability_config.py`
Expected: PASS.

- [ ] **Step 6: Document the operating contract**

Add a short `### Metrics and alert rules` section to `docs/OPERATIONS.md`: scrape `/metrics` only from the private network; the files in `deploy/observability/` encode the 120 second p95 objective; counters and histograms are per process and reset on restart.

- [ ] **Step 7: Run the full gates and commit**

```bash
POPIFY_ENV=development .venv/bin/python -m pytest -q --cov
.venv/bin/ruff check .
.venv/bin/mypy
git add deploy/observability tests/test_observability_config.py docs/OPERATIONS.md
git commit -m "feat: ship Prometheus scrape and queue-wait alert rules"
```

Expected: all gates pass before the commit runs.

---

### Task 4: Pin the migration ledger fail-closed behavior

**Files:**
- Create: `tests/test_schema_ledger.py`

**Interfaces:**
- Consumes: `schema.migration_paths()`, `schema.applied_versions(executor)`, `schema.ledger_is_current(executor)`, `schema.pending_migrations(executor)`, and the module constant `schema.MIGRATIONS`.
- Produces: no production change unless a test exposes a real gap; expected outcome is tests only.

- [ ] **Step 1: Write the ledger tests**

Create `tests/test_schema_ledger.py`:

```python
import pytest

from app import schema


class Ledger:
    def __init__(self, versions):
        self.versions = list(versions)

    def execute(self, _statement):
        versions = self.versions

        class Result:
            def scalars(self):
                return iter(versions)

        return Result()


def test_migration_paths_are_sorted_and_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "MIGRATIONS", tmp_path)
    (tmp_path / "002_second.sql").write_text("")
    (tmp_path / "001_first.sql").write_text("")
    assert [path.name for path in schema.migration_paths()] == ["001_first.sql", "002_second.sql"]
    (tmp_path / "001_first.sql").unlink()
    (tmp_path / "002_second.sql").unlink()
    with pytest.raises(RuntimeError, match="missing"):
        schema.migration_paths()


def test_pending_migrations_requires_a_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(schema, "MIGRATIONS", tmp_path)
    names = ["001_first.sql", "002_second.sql", "003_third.sql"]
    for name in names:
        (tmp_path / name).write_text("")
    assert [path.name for path in schema.pending_migrations(Ledger([]))] == names
    assert [path.name for path in schema.pending_migrations(Ledger(names[:2]))] == names[2:]
    assert schema.pending_migrations(Ledger(names)) == []
    with pytest.raises(RuntimeError, match="prefix"):
        schema.pending_migrations(Ledger(["002_second.sql"]))
    assert schema.ledger_is_current(Ledger(names))
    assert not schema.ledger_is_current(Ledger(names[:2]))
```

The committed test strengthens this characterization: the fake ledger asserts `ORDER BY version`, a reverse-order glob stub proves `sorted()` is applied, and a full-length permuted history must not be current. Those three mutations all survive the snippet above.

- [ ] **Step 2: Run them**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_schema_ledger.py`
Expected: PASS. If any test fails, fix `app/schema.py` to restore fail-closed behavior before continuing; do not weaken the test.

- [ ] **Step 3: Confirm the coverage lift**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q --cov --cov-report=term-missing tests/test_schema_ledger.py`
Expected: `app/schema.py` at or above 95 percent.

- [ ] **Step 4: Commit**

```bash
git add tests/test_schema_ledger.py
git commit -m "test: pin migration ledger ordering and fail-closed behavior"
```

---

### Task 5: Best-effort n8n wake-up dispatch

**Files:**
- Create: `app/dispatch.py`
- Modify: `app/config.py` (one field), `app/routes/integrations.py`, `app/routes/console.py`
- Modify: `.env.example`, `docker-compose.yml`, `docs/OPERATIONS.md`
- Create: `tests/test_dispatch.py`

**Interfaces:**
- Consumes: `settings.n8n_dispatch_enabled`, `settings.n8n_base_url`, `settings.preview_mode`, and the existing n8n webhook paths.
- Produces: `dispatch.notify(background: BackgroundTasks, kind: str) -> bool` and `dispatch.reset() -> None`. `kind` is one of `orders`, `support`, `approvals`. The function returns `True` only when it scheduled a notice.

- [ ] **Step 1: Add the disabled-by-default setting**

In `app/config.py`, next to the other n8n fields, add `n8n_dispatch_enabled: bool = False`. In `.env.example`, add `N8N_DISPATCH_ENABLED=false` under `N8N_WEBHOOK_SECRET`. In `docker-compose.yml`, under the `api` environment block, add `N8N_DISPATCH_ENABLED: "${N8N_DISPATCH_ENABLED:-false}"`.

- [ ] **Step 2: Write the failing dispatch tests**

Create `tests/test_dispatch.py`:

```python
import asyncio
import logging

import httpx
import pytest
from starlette.background import BackgroundTasks
from workflows_common import client, sig

from app import dispatch
from app.config import settings


@pytest.fixture(autouse=True)
def clean_dispatch():
    dispatch.reset()
    yield
    dispatch.reset()


def test_dispatch_is_off_until_enabled(monkeypatch):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", False)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is False


def test_dispatch_debounces_a_burst(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)
    monkeypatch.setattr(dispatch, "_post", lambda kind: calls.append(kind))
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is True
    assert dispatch.notify(background, "orders") is False
    asyncio.run(background())
    assert calls == ["orders"]


def test_dispatch_failure_is_logged_and_swallowed(monkeypatch, caplog):
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(settings, "preview_mode", False)

    def boom(*args, **kwargs):
        raise httpx.ConnectError("n8n down")

    monkeypatch.setattr(dispatch.httpx, "post", boom)
    background = BackgroundTasks()
    assert dispatch.notify(background, "orders") is True
    with caplog.at_level(logging.WARNING, logger="commerceops"):
        asyncio.run(background())
    assert "workflow_dispatch_failed" in caplog.text


def test_order_webhook_schedules_one_dispatch(monkeypatch):
    posts = []
    monkeypatch.setattr(settings, "shopify_webhook_secret", "dispatch-secret")
    monkeypatch.setattr(settings, "shopify_store_domain", "demo.myshopify.com")
    monkeypatch.setattr(settings, "n8n_base_url", "http://n8n.test")
    monkeypatch.setattr(settings, "n8n_dispatch_enabled", True)
    monkeypatch.setattr(
        dispatch.httpx,
        "post",
        lambda url, **kwargs: (
            posts.append(url) or httpx.Response(200, request=httpx.Request("POST", url))
        ),
    )
    raw = b'{"id": 77, "name": "#77", "updated_at": "2026-11-01T00:00:00Z"}'
    headers = {
        "X-Shopify-Hmac-SHA256": sig(raw, "dispatch-secret"),
        "X-Shopify-Webhook-Id": "dispatch-check",
        "X-Shopify-Shop-Domain": "demo.myshopify.com",
    }
    assert client.post("/webhooks/shopify/orders", content=raw, headers=headers).status_code == 202
    assert posts == ["http://n8n.test/webhook/commerceops/orders/process"]
```

The committed webhook test sets `dispatch.MIN_INTERVAL_SECONDS = 0.0` so a duplicate `notify` would produce two POSTs and fail the equality; debounce remains covered by its own test. A focused 500-response test verifies non-2xx is logged and swallowed.

- [ ] **Step 3: Run them and confirm the module is missing**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_dispatch.py`
Expected: FAIL with `ModuleNotFoundError: No module named app.dispatch`.

- [ ] **Step 4: Implement `app/dispatch.py`**

`PATHS = {"orders": "orders/process", "support": "support/triage", "approvals": "exceptions/scan"}`. `MIN_INTERVAL_SECONDS = 2.0`. Keep `_last_notice` behind a `threading.Lock`. `notify` returns `False` when the kind is unknown, dispatch is disabled, or preview mode is on. Otherwise it checks and updates the per-kind timestamp under the lock, returns `False` inside the debounce window, and schedules `_post(kind)` with `background.add_task`. `_post` posts `{"event": "work_available", "kind": kind}` with a 2 second timeout to `{n8n_base_url}/webhook/commerceops/{path}`, calls `response.raise_for_status()` so non-2xx counts as failure, and catches `httpx.HTTPError`, logging one JSON line with event `workflow_dispatch_failed`, the kind and the exception class name.

- [ ] **Step 5: Run the unit tests**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_dispatch.py -k "not webhook"`
Expected: PASS.

- [ ] **Step 6: Wire the three call sites**

Import `notify` with `from app.dispatch import notify`. In `app/routes/integrations.py`, add `background: BackgroundTasks` to `shopify_order` and call `notify(background, "orders")` after `db.refresh(delivery)`. Add the same parameter to `support_api` and call `notify(background, "support")` after `queue_support` returns. In `app/routes/console.py`, add the parameter to `approval_decision`, capture the return value of `decide_approval`, and call `notify(background, "approvals")` when the decision is `approved`.

- [ ] **Step 7: Run the dispatch and route tests**

Run: `POPIFY_ENV=development .venv/bin/python -m pytest -q tests/test_dispatch.py tests/test_workflow_intake.py tests/test_workflow_support.py tests/test_workflow_approvals.py`
Expected: PASS, including the webhook test that asserts exactly one POST.

- [ ] **Step 8: Document the contract**

Add `### Wake-up dispatch` to `docs/OPERATIONS.md`: disabled by default; enabling posts a best-effort notice to the existing webhook after durable enqueue; a failed POST is logged as `workflow_dispatch_failed` and never changes the response or rolls back the enqueue; polling remains the durable path; at most one notice per workflow every two seconds per process.

- [ ] **Step 9: Run the full gates and commit**

```bash
POPIFY_ENV=development .venv/bin/python -m pytest -q --cov
.venv/bin/ruff check .
.venv/bin/mypy
git add app/dispatch.py app/config.py app/routes .env.example docker-compose.yml docs/OPERATIONS.md tests/test_dispatch.py
git commit -m "feat: wake n8n on enqueue with a best-effort dispatch"
```

---

### Task 6: Final verification and changelog

**Files:**
- Modify: `README.md` (verification paragraph, line 58)
- Modify: `CHANGELOG.md` (Unreleased section)

- [ ] **Step 1: Run every gate one final time**

```bash
POPIFY_ENV=development .venv/bin/python -m pytest -q --cov
.venv/bin/ruff check .
.venv/bin/mypy
.venv/bin/python -m scripts.validate_workflows
.venv/bin/python -m scripts.validate_workflow_contract
node --test scripts/test_n8n_retention.cjs
```

Expected: all pass. Record the actual test count and coverage percentage.

- [ ] **Step 2: Update the README verification paragraph**

Replace the stale test count and coverage with the measured values. Keep the sentence structure and the claim that the preview is not counted as live n8n verification.

- [ ] **Step 3: Update the changelog**

Under `## [Unreleased]`, add bullets for the service package split, the queue-wait histogram and alert pack, the migration ledger tests, and the opt-in dispatch. Put behavior changes under `### Added` and structural changes under `### Changed`. If Task 5 was skipped at the cut line, omit the dispatch bullet and say so in the final summary.

- [ ] **Step 4: Commit and confirm a clean tree**

```bash
git add README.md CHANGELOG.md
git commit -m "docs: record five-hour hardening results"
git status --short
```

Expected: commit succeeds and `git status --short` prints nothing.

---

## Execution Notes

- Cut line: if the clock passes 4:20 before Task 5 starts, skip Task 5 and run Task 6 without the dispatch bullet. The first five tasks still leave the project greener, smaller and measurable.
- Do not reorder tasks. Task 3 depends on the Task 2 series names; Task 5 imports the Task 1 module paths.
- If the service split exceeds its box, stop after `common.py` and `approvals.py`, keep the package valid, commit, and skip the rest; a partially split package with green tests is acceptable, a half-edited module is not.
- If the dispatch integration test proves flaky because background tasks run outside the test portal, keep the three unit tests and drop only the webhook integration test; do not delete the route wiring.
