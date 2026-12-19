# Roadmap foundation: request boundaries and operational readiness

Baseline: main at `1fa9420c68986b6afc272a85c383ad641bb62a14` (25 November 2026). This is an incremental engineering change; PoPify remains a single-store, mock-action portfolio application.

## Request and database boundaries

- Mutation bodies are limited before parsing: 1,000,000 bytes for the Shopify order webhook and 128 KiB for other POST/PUT/PATCH/DELETE routes. Actual streamed bytes are counted even when Content-Length is absent or inaccurate. The original bytes are replayed for HMAC validation.
- Invalid Unicode credentials/signatures fail safely; empty configured internal credentials cannot authenticate workers. The configured demo identity is development-only. Managed production identities use PostgreSQL-backed roles, password hashes and expiring sessions revoked on account changes or logout; see OPERATOR_IDENTITY.md.
- Production startup rejects invalid environment names and known example secret placeholders. The local preview remains isolated.
- Database connection errors return a generic 503, with a correlation ID and a structured event. SQL parameter values are hidden from SQLAlchemy exception formatting. PostgreSQL connections are checked before checkout. This is not a guarantee against all sensitive logging.
- Reverse proxies should independently enforce request size, request timeouts, connection and traffic limits, trusted proxy configuration, HTTPS and private admin access. The application limit is per request, not distributed rate limiting or a total memory bound. Do not expose the local Compose stack publicly.

## Deployment gates and verification

Use the existing `python -m scripts.verify local`, `postgres`, `reviewer` and `demo` commands in their documented disposable environments. The new regression tests cover Unicode authentication, blank integration secrets, oversized and streamed requests, exact byte replay, stale operator identity and database failure responses. Existing signed-webhook and approval/recovery tests remain important. The continuation adds PostgreSQL concurrency and managed-identity verifiers, browser keyboard and axe checks, disposable ingress/outage/restore drills, and index measurements. Check the exact revision's CI results; manual screen-reader review, representative workload and deployed-environment evidence remain required.

| Gate | Evidence needed before proceeding |
| --- | --- |
| Public staging | Verified identity and permissions, traffic limits, TLS, protected admin interfaces, monitoring, secret handling, recovery |
| Real merchant data | Data inventory, access scope, retention and deletion policy, approved processing and tested restore |
| Shopify integration | Authorized development store, signature/replay/out-of-order checks and end-to-end queue measurements |
| Live provider actions | Provider sandbox, least privilege, stable idempotency, reconciliation after ambiguous submission, explicit authorization |
| Shared multi-store | Verified tenant isolation in all routes, jobs, records and audit data; demonstrated demand |

## Remaining roadmap work

Managed identities and authorization, readiness and operational status, a logical backup/restore drill, payload minimization, retention inventory, browser checks and measured indexing are implemented in this branch. Remaining gates include external alerting and deployed ingress verification, approved retention/deletion policy, encrypted offsite backups with an agreed RPO/RTO, manual accessibility review and representative end-to-end queue measurements. See OPERATIONS.md. Preserve current n8n orchestration, PostgreSQL state and evidence-bound human approval. The measured one-minute single-item order schedule exceeded the proposed queue p95 in a low-rate synthetic workload. The order and mock support schedules initially requested three items with independent transactions. The measured 36-item overload exposed order queue growth; both schedules now request up to five, retaining existing API limits and per-item transactions. External AI remains single-item. The 2895765 run verified both 120-second queue gates in the 12-pair synthetic workload; overload and merchant workload evidence are separate. In-process API latency does not establish end-to-end capacity.

Keep a monthly maintenance/risk review and quarterly restore/accessibility/capacity checkpoint. The [roadmap risk register](ROADMAP_RISKS.md) records the current evidence, open risks and prioritized backlog. A read-only or mock-action pilot can precede a live provider integration. External credentials, infrastructure expenditure, actual customer records and production deployment are separate prerequisites; no live actions are enabled by this change.

## Original program decision gates (recovered project record)

The November 2026–May 2028 program keeps the FastAPI/PostgreSQL/n8n modular monolith, the original seven continue/defer/cancel decision gates, and the original evidence and authorization requirements. This summary records their dependencies; it is not a replacement for any more detailed original criteria.

| Decision gate | Evidence required before advancing |
| --- | --- |
| M1 — December 2026 | Baseline, risk register and prioritized backlog |
| M3 — February 2027 | Security and identity, backend authorization and negative tests, reproducible regression and verified restore objectives |
| M6 — May 2027 | Secure HTTPS staging and rollback, zero critical security findings, Shopify development-store replay and stale-event checks, accessible operator workflows, failure recovery and representative measured workloads |
| M9 — August 2027 | Authorized controlled merchant pilot, approved privacy and retention, measured reliability and feedback |
| M12 — November 2027 | Measured business value and commercialization decision |
| M15 — February 2028 | Stabilization and evidence-based expansion reassessment |
| M18 — May 2028 | Sustainable operation, ownership and maintenance |

The current repository gates include an 85% coverage floor (stricter than the earlier 84% floor), 500 ms p95 acknowledgment, and 120-second normal queue p95; the pre-existing synthetic overload and mixed regression criteria also remain unchanged. Synthetic CI evidence does not replace independently reviewed security, manual accessibility, real offsite custody, deployed recovery objectives, authorized sandbox credentials or merchant-pilot evidence. Keep mock-only execution and durable polling while completing independently actionable technical prerequisites.


The consolidated identity continuation adds a bounded, explicitly approved
maintenance pause with atomic global session revocation and serialized
new-login denial. The trusted terminal procedure is documented in
OPERATOR_IDENTITY.md. This closes the reauthentication gap during an
approved policy-change window without disabling accounts or cancelling
independently authorized work. Exact-revision tests and independent
security review remain required; no formal gate is closed.


Shopify readiness now includes preserving previously observed business
facts across newer partial receipts, while retaining the latest minimized
source payload and strictly increasing timestamp rule. Actual provider
payload semantics require independently authorized development-store
verification; local regression is not external acceptance.

For pending unlinked reply reviews, an explicit reviewer-confirmed first
order link now supports late order arrival without approving a changed
draft or replacing an existing link. The original snapshot remains in the
revision history. External integration and independent review remain open.
