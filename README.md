# PoPify

A local e-commerce operations application demonstrating durable order intake, support triage, delivery-delay review, and human-approved **mock** actions with FastAPI, PostgreSQL, and three n8n workflows.

## Start here

For a fast, isolated recovery walkthrough that does not need Docker, install the pinned dependencies and run:

```sh
python -m pip install -r requirements-test.lock -e '.[test]'
python -m scripts.verify reviewer
```

To interact with the preview, run `python -m scripts.preview --port 8002`, then open `http://127.0.0.1:8002` and sign in with `preview` / `preview-only`. Preview data is disposable SQLite; it does not run n8n.

For the **real local n8n walkthrough**, use the [isolated Docker setup](docs/LOCAL_STACK_SETUP.md). Once `db`, `api`, and `n8n` are healthy, run this one command from the repository root in the same terminal:

```sh
docker compose -p "$POPI_PROJECT" exec -T api python -m scripts.demo
```

It creates synthetic records, invokes all three local n8n workflows, and prints the linked saved result. It uses mock actions and does not call Shopify, OpenAI, or customer messaging services.

[Reviewer walkthrough](docs/REVIEWER_WALKTHROUGH.md) · [Operator login](http://localhost:8001/login) · [Overview](http://localhost:8001/) · [Guided demo](http://localhost:8001/demo) · [n8n editor](http://localhost:5678) · [API health](http://localhost:8001/health)

## Architecture

```mermaid
flowchart LR
  S[Shopify signed webhook] --> I[FastAPI: raw HMAC verification]
  I --> D[(PostgreSQL durable deliveries)]
  F[Authenticated support form / intake API] --> C[(Queued support cases)]
  N1[n8n 01: order worker] --> B[FastAPI business rules]
  D --> N1
  C --> N2[n8n 02: support worker]
  N2 --> B
  B --> O[(Orders, drafts, pending approvals)]
  U[Operator: inspect facts and decide] --> O
  N3[n8n 03: scan delays and run due actions] --> B
  O --> N3
  B --> M[Approval-gated mock action adapter]
  M --> A[(Execution records and audit timeline)]
  A --> UI[Operator console]
```

There is no custom scheduler. Each workflow runs once per minute in n8n. FastAPI stores retry eligibility and state; n8n initiates the next worker call. The dashboard and intake API enqueue work without executing it. Manual local n8n triggers run the same workers immediately.

| Workflow | Work per run | Local POST trigger |
| --- | --- | --- |
| 01 — Order intake | Process up to five due deliveries | `/webhook/commerceops/orders/process` |
| 02 — Support triage | Process up to five due mock inquiries | `/webhook/commerceops/support/triage` |
| 03 — Exceptions and actions | Detect delayed orders; process up to 20 due approved actions | `/webhook/commerceops/exceptions/scan` |

The trigger URLs use port 5678 and are local demo conveniences. They return worker summaries and do not accept customer payloads. The n8n editor shows its own execution history. Successful workflow data contains worker summaries; error payload persistence is disabled. Original customer messages remain in the protected operator application.

## Current verification

Pre-PR local verification on December 8, 2026 in a worktree based on `4e10e04`: **396 tests passed** with **90.05% statement coverage**, Ruff lint and formatting passed, and all three workflow exports and the workflow action contract validated. On disposable PostgreSQL 16.15, the fresh and populated migration chains through `0011_audit_append_only.sql`, the PostgreSQL concurrency suite, and the managed-identity HTTP verifier all passed. All audit updates, deletes and truncations were rejected with `55000`, while the original evidence survived.

The new concurrent load verifier used eight signed-intake producers and a `1,2,4,8` worker curve. Each 80-event round processed `80/80` deliveries with a persisted wait timestamp, all ten exact duplicate replays returned `200` with the original delivery ID, every intake request returned `202`, and no unexpected worker status occurred. Across the four rounds, intake p95 was **15.864–27.056 ms**, receipt-to-processing p95 was **0.223–0.318 s**, and measured throughput was **262.527–357.844 items/s**. These are loopback HTTP results against one API process and disposable PostgreSQL; n8n was stopped and no provider was called. They are capacity evidence, not a production SLA.

The runtime lock matches the exact dependencies in `pyproject.toml`; CI installs the lock and editable project together to catch future drift. The hosted workflows remain the authoritative source for the unavailable local Docker/n8n check, `mypy`, dependency audit, browser, PITR, restore and scheduled-workflow results. A synthetic preview and this loopback benchmark are not counted as live n8n verification.

The application exposes a Prometheus `/metrics` endpoint (bounded per-route request counters, route-labelled duration summaries and process uptime; aggregate only) and emits one-line JSON for every application log record in production. The operator routes live in `app/routes/` (`accounts`, `console`, `demo`, `health`, `integrations`); `app/main.py` only assembles the application. The legacy local-mode login limiter and mutation caps are in-process; managed login budgets are persisted and shared across processes. Run the local development stack with one API replica as recorded in [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Setup

Requires Docker Desktop with Compose. From the repository root:

```sh
# First installation only. Create .env only when it does not already exist.
if [ ! -e .env ]; then
  (set -C; cat .env.example > .env) || { echo '.env appeared during setup; inspect it and retry.' >&2; exit 1; }
fi
docker compose up --build -d
```

Before the **first** start, replace `POSTGRES_PASSWORD`, `APP_SECRET`, `OPERATOR_PASSWORD`, `N8N_WEBHOOK_SECRET`, and `N8N_ENCRYPTION_KEY` in `.env` with unique values. Use a long URL-safe password for PostgreSQL; Compose builds the matching database URL from the configured database name, username, and password. Production requires at least 32 characters for `APP_SECRET`, `N8N_WEBHOOK_SECRET`, and `N8N_ENCRYPTION_KEY`, ; production accounts are provisioned with passwords of 12–256 characters. Keep an existing n8n encryption key stable: changing it breaks decryption of existing encrypted state. Do not expose this stack publicly. Published ports bind to `127.0.0.1`.

The operator login is limited to five failed attempts per client address and account in a 15-minute window; another failed request while limited returns HTTP 429 with a `Retry-After` header. In legacy local mode a correct password can still sign in while limited; managed identity mode enforces the persisted budget before password verification. The isolated preview keeps its fixed demonstration login behavior.

No Shopify or LLM credentials are needed for mock mode. Named volumes preserve PostgreSQL and n8n across ordinary restarts. Do not use `docker compose down -v` to troubleshoot.

On startup, SQL migrations apply transactionally. n8n imports and publishes the three versioned workflow exports when their content changes, retaining their stable IDs. Before an update, it exports existing workflows to `/home/node/.n8n/commerceops-before-update.json` inside its volume. An unrelated or inactive workflow is not deleted. Edits to these three workflows in the n8n editor should be exported back into the repository before changing the bundled files.

For an isolated full-stack review, follow the [disposable reviewer setup and cleanup](docs/LOCAL_STACK_SETUP.md). It uses a unique Compose project and leaves the default project, its volumes, and any existing `.env` untouched.

### Isolated interface preview without Docker

After installing the project dependencies, run:

```sh
python -m scripts.preview --port 8002
```

Open `http://127.0.0.1:8002` and sign in with `preview` / `preview-only`. This creates a disposable SQLite database in a temporary directory and seeds synthetic pending, completed, rejected, retryable, exhausted, ambiguous, evidence-changed, unsupported-action, support-recovery, and delivery-recovery records. The Guided demo page offers saved examples and an interactive scenario runner. Choose pending, success, rejection, transient failure, exhaustion, stale evidence, uncertain execution, or a blocked action; each new run starts with a saved synthetic inquiry and a pending human decision. Approval applies only that run's mock outcome, while rejection records no execution. Review the linked order, inquiry, approval revisions, execution attempts, and correlated audit history. Reconciliation assertions are append-only: an unknown result can be followed by later evidence; contradictory definite claims enter a disputed, blocked state until another supported conclusion is recorded. Confirmed non-execution permits a fresh pending approval; confirmed completion closes recovery; neither rewrites the original ambiguous execution. Long scenario histories are paginated while the current approval and authoritative reconciliation remain visible. Preview mode ignores `.env` integration settings, forces mock LLM behavior, clears Shopify/OpenAI credentials and the n8n endpoint, and blocks webhook/worker routes. The persistent preview banner identifies the isolated data; n8n, paid services, and external actions are unavailable. Stop the process with Ctrl+C; its temporary database is removed when it exits. This preview is for interface and recovery-state review; it does **not** verify PostgreSQL concurrency or execute any n8n workflow.

For a short reviewer walkthrough, open **Guided demo → Five-minute reviewer path** in the preview. Start the success run, inspect its order and support evidence, approve the mock reply, and follow the saved result. Then start the recovery run, approve once to record a simulated timeout, append a confirmed-non-execution assertion with a synthetic supporting reference, create the fresh approval, and approve it. The final reviewer result connects the original ambiguous attempt, operator assertion, replacement revision, and separate successful local mock execution without implying provider verification. The scenario page shows the same readable event language used by ordinary order, support, approval, and delivery pages.

To verify that recovery journey automatically against a fresh disposable preview process, run `python -m scripts.verify reviewer`. It signs in, records an ambiguous mock attempt, asserts non-execution, creates and approves a fresh revision, and then appends conflicting later evidence. The command checks the saved outcome shown after each step, validates the three workflow exports, and prints the checked commit, environment, and live n8n prerequisite. It leaves the normal local database untouched. Run `python -m scripts.verify demo` separately to exercise real local n8n workflows when Docker is available.

Every ordinary record page begins with its current persisted state and one supported next action. Its **Operational journey** is a bounded, paginated history across related records and decisions; links and history pagination retain the originating queue search, status, and page context. Raw audit details remain available under each readable event for verification.

The dashboard counts completed mock actions only when an approved decision, succeeded approval state, and succeeded execution record agree. If a terminal decision conflicts with its saved execution, the approval appears in the **Blocked** recovery category with an investigation step; the record and scenario pages do not claim completion. A completed ambiguity recovery links directly to the original assertion and the fresh approval's saved result.
An inconsistent historical approval remains discoverable after replacement, so an operator can investigate the original record alongside its successor.

## Five-minute demonstration

Run the repeatable demonstration:

```sh
docker compose -p "$POPI_PROJECT" exec -T api python -m scripts.demo
```

It adds a fresh synthetic order aged 72 hours, invokes all three **real local n8n workflows**, queues a matched support inquiry, signs into the operator API, approves only this run's mock tasks, and checks the outcome. It repeats a decision and worker call to verify one execution record. It prints record links and the measured receipt-to-persistence duration. Existing data is retained. It drains up to 50 queued deliveries/cases if earlier work is ahead of its records. Run with default mock failure settings for the success scenario.

For an interview walkthrough on the full local stack, open [Guided demo](http://localhost:8001/demo), click **Start guided demo**, and follow the linked records from the same page. It refreshes while queued work is active. Each “run now” control calls the actual published n8n webhook; the scheduled workers remain the normal path. The demo inserts only synthetic records and never sends messages or performs real financial actions. In the isolated preview, `/demo` instead lists persisted synthetic examples; it does not start the workflow walkthrough.

Each isolated scenario stage names the saved customer inquiry, linked synthetic order and draft, human decision and actor, and persisted execution or rejection. The stage text is derived from the current records, so a retry or reconciliation is reflected after the operator acts. Stale approval form submissions are idempotent: replaying an old approval after rejection cannot change the saved decision or create an execution.

The exhaustion run records one actual mock attempt at a time. Wait for each stored backoff deadline and run the next due attempt until the budget is used; then inspect the record and explicitly queue a recovery attempt. A replacement approval in an ambiguity run does not inject a second synthetic timeout. Earlier executions retain their own reconciliation history even after replacement: record later evidence on the original approval. Conflicting evidence returns that record to the uncertain recovery queue and blocks further related actions, while an already completed action remains recorded.

The five stages shown in the walkthrough are:

1. **Order intake:** a synthetic order event is persisted in PostgreSQL and processed by workflow 01.
2. **Delay detection:** workflow 03 finds the order past the configured threshold and creates an operator review task.
3. **Support draft:** submit the prefilled synthetic inquiry; workflow 02 triages it and associates verified order facts.
4. **Approval:** open the linked draft approval and approve the mock reply. The delay review is separately linked.
5. **Outcome:** workflow 03 executes only the approved mock action and records its result in the audit timeline.

Each row links directly to its order, case, or approval. “Queued”, “processing”, “awaiting review”, “completed”, and failure states reflect persisted application records; worker success by itself does not mark the business action successful.

For repeatable recovery-state review when Docker is unavailable, use the isolated preview above. Its queues include retryable, exhausted, ambiguous, evidence-changed, unsupported-action, and blocked outcomes; the Approvals queue contains pending, completed, rejected, and blocked decisions; and the overview links to the matching support and delivery recovery queues. These are coherent synthetic records and audit entries, not evidence of n8n execution. Approval controls in preview update only its temporary database; they never schedule a live workflow. The scenario workspace can start a new run without changing an earlier one, and the scenario page reports stale evidence before the operator attempts approval.

For a command-line interview walkthrough:

1. **0:00–1:00:** Open the overview. Explain mock mode, pending decisions, and event-derived workflow activity.
2. **1:00–2:00:** Run the command above. Open the printed order link and show the delayed-order exception and linked support case.
3. **2:00–3:00:** In **New inquiry**, use that order reference, `alex@example.test`, and “Please refund this order.” Submit; it first appears queued. Wait for n8n or invoke `curl -X POST http://localhost:5678/webhook/commerceops/support/triage`.
4. **3:00–4:00:** Open the draft and related approvals. Explain known facts, policy, missing information, and the approval boundary. Approve one mock task. Its state becomes queued.
5. **4:00–5:00:** Wait for n8n or invoke `curl -X POST http://localhost:5678/webhook/commerceops/exceptions/scan`. Refresh the task and inspect the actor, decision time, attempt, mock result, and correlated order timeline.

The demo seeds a durable synthetic delivery directly and labels its audit event accordingly. It does not pretend to receive a live Shopify event. To separately exercise signed HTTP intake, configure a local test `SHOPIFY_WEBHOOK_SECRET`, recreate the API container, and run from a Python environment with the project installed:

```sh
python -m scripts.send_demo_webhook
```

Then wait for the order workflow or trigger it manually. A configured real Shopify secret is unnecessary for this synthetic check.

## Operator interface

The overview, approval, recovery, and earlier scenario screenshots below are retained captures from previous isolated-preview reviews. The later-evidence scenario captures show the disposable SQLite preview at 1280×813 and 390×844, with a completed replacement and a link to the original disputed execution. The current operational-journey captures show approval #1 at 1440×900 and 390×844. All captures show synthetic records and do not verify n8n execution.

![Operator overview with recovery priority](docs/screenshots/overview-preview.jpg)
![Approval request, policy, order facts, and persisted retry recovery](docs/screenshots/approval-preview.png)
![Interactive guided scenario entry](docs/screenshots/guided-demo-preview.png)
![Mobile recovery workspace with keyboard skip-link focus](docs/screenshots/mobile-recovery-focus-preview.png)
![Unified recovery workspace](docs/screenshots/recovery-preview.png)
![Current isolated recovery workspace at desktop width](docs/screenshots/recovery-desktop-preview.png)
![Current isolated recovery workspace at mobile width](docs/screenshots/recovery-mobile-preview.png)
![Stale approval with reviewed and current evidence side by side](docs/screenshots/approval-freshness-preview.png)
![Guided ambiguous-outcome scenario and operator reconciliation at desktop width](docs/screenshots/scenario-reconciliation-desktop.jpg)
![Earlier guided scenario mobile layout](docs/screenshots/scenario-reconciliation-mobile.jpg)
![Later evidence on an earlier execution, desktop](docs/screenshots/scenario-later-evidence-desktop.jpg)
![Later evidence on an earlier execution, mobile](docs/screenshots/scenario-later-evidence-mobile.jpg)
![Current five-minute reviewer path at desktop width](docs/screenshots/reviewer-path-desktop.jpg)
![Current five-minute reviewer path at mobile width](docs/screenshots/reviewer-path-mobile.jpg)
![Current approval detail and operational journey at desktop width](docs/screenshots/operational-journey-desktop.jpg)
![Current approval detail and operational journey at mobile width](docs/screenshots/operational-journey-mobile.jpg)
![Blocked recovery workspace at desktop width, synthetic preview](docs/screenshots/recovery-consistency-desktop.jpg)
![Blocked recovery workspace at mobile width, synthetic preview](docs/screenshots/recovery-consistency-mobile.jpg)
![Ambiguous approval and working recovery guidance at desktop width, synthetic preview](docs/screenshots/reconciliation-action-desktop.jpg)
![Ambiguous approval and working recovery guidance at mobile width, synthetic preview](docs/screenshots/reconciliation-action-mobile.jpg)

The console includes overview metrics, order/support/approval/delivery queues, and one recovery workspace spanning pending decisions, waiting and eligible retries, exhausted attempts, stale evidence, uncertain outcomes, and blocked contracts. Dashboard totals and workspace rows share the same bounded query rules. Each state has a direct filter link; replaced revisions leave active recovery totals unless later evidence makes their execution uncertain again. Search, filters, and pagination are preserved through record navigation and decisions. Approval pages show source facts, revision lineage, and an audit timeline correlated to the support case or order. Delay review records retain threshold and timing evidence. Failed support cases and deliveries offer recovery controls; action failures explain retry timing and block blind retry of ambiguous results. Browser mutations require authenticated sessions and CSRF tokens.

Queued records offer a refresh control. POST buttons display a working state and disable duplicate submissions; server constraints and transactions provide the actual safety. Missing records, authentication failures, validation problems, and empty search results have readable states. No external font or image dependency is required.

### Metrics

- **Orders processed:** count of persisted order records, including historical synthetic fixtures.
- **Pending approvals/open exceptions:** current pending tasks, not lifetime incident totals.
- **Mock actions completed:** unique successful execution records.
- **Recovery count:** active failed, retryable, exhausted, ambiguous, evidence-changed, or unsupported action records plus failed/exhausted deliveries and support cases. Replaced approval revisions return to the uncertain count when later evidence disputes their execution. Each overview count links to the queue containing those records.
- **Receipt to persistence:** mean duration across the latest 500 processed deliveries, with sample count. This includes queue wait and is not pure API latency.
- **Automation activity:** actual authenticated worker calls. Older than three minutes is shown as no recent activity; this is not a claim that the n8n process is down. Last completed work is shown separately from idle polls.
- **Worker failures:** a failed business attempt is recorded separately from idle polls and completed business work. A guided trigger request alone does not count as a worker call.
- **Oldest intake queue age:** age in whole minutes of the oldest received delivery or queued support case. Approved actions are excluded because their original record creation time predates approval.
- **Due retries/exhausted:** retryable delivery, support, and action records whose deadline has passed; and records whose retry budget is exhausted. These are current counts, not lifetime totals.

No manual-time-saved or business-impact estimate is reported.

## Correctness and recovery

- Raw-body HMAC is checked before Shopify payloads are accepted. Unique delivery IDs handle concurrent duplicate requests. A valid delivery is stored before the API returns 202.
- PostgreSQL row locks serialize duplicate workers. Transaction-scoped advisory locks serialize all deliveries for the same store/order, including concurrent first inserts. Only a strictly newer source timestamp updates an existing order.
- Support order association requires both reference and email within the configured store. This is a matching check, not proof of customer identity: intake is restricted to authenticated operators or the internal integration secret, and no public order lookup is exposed.
- Support request keys deduplicate exact repeated intake; reusing a key with different message, order reference, or email returns HTTP 409. Triage creates pending reply and, when appropriate, refund/cancellation review tasks. Required missing-information flags are appended after the LLM response and cannot be removed by it.
- Operator decisions only queue actions. Every new approval stores a canonical hash of the action and evidence shown for review; the execution record stores the same action/hash pair. Before approval and again before execution, the service compares that snapshot to the current order, inquiry, matched customer/order email and reference, draft, and policy. A matching hash proves snapshot integrity only; it does not prove that current facts remain unchanged. Stale evidence and unsupported action contracts are blocked before the mock adapter runs. Legacy approvals keep their original facts, decision, actor, timestamps, and attempts; when their evidence is incomplete or stale they cannot be newly executed and can be replaced with a numbered approval revision when a safe action is supported. Replacements retain the original record and audit correlation. Approval locks and unique idempotency keys serialize concurrent execution. Success and ambiguous results are terminal for automatic retries. An ambiguous result can only be resolved by an authenticated, CSRF-protected operator assertion with an explanation and reference for definite outcomes; the original execution remains recorded as ambiguous and no provider is queried. Confirmed completion closes recovery, confirmed non-execution permits only a new pending approval, and still unknown stays blocked.
- Approval revisions are schema migration `0005_approval_revisions.sql`: the unique key includes a revision, and an optional replacement link records lineage. Existing approvals migrate as revision 1 without rewriting their snapshot or decision.
- Delayed-order detection examines at most 100 eligible orders per call using the `0006_delayed_order_scan_index.sql` `(fulfillment_status, created_at, id)` index and reports whether more remain. Orders with any prior delay approval are skipped, so rejected or superseded tasks are not recreated automatically; operators can use the explicit fresh-approval path for stale eligible decisions. Record timelines show the latest 100 related audit entries, and related order cases/approvals are bounded.
- Each worker performs one attempt per item. Retryable failures persist `next_attempt_at`, using exponential delay from `RETRY_BASE_SECONDS`, capped at one hour. The mock `MOCK_RETRY_AFTER_SECONDS` is a lower bound simulating a provider's Retry-After delay. There is no live outbound action provider and no claim of tested live rate-limit handling.
- Approved actions pass through a provider-neutral contract exercised only with deterministic fake/mock adapters in tests. Local execution and guided preview remain simulated; no provider sandbox or external action is called by this contract.
- Manual requeue preserves any existing retry deadline; repeated clicks cannot shorten backoff or enqueue duplicate work.
- Exhausted items require operator requeue. Requeue retains attempt history; an exhausted action gets one additional recovery attempt. An ambiguous action has **no retry button**. An approval blocked by an earlier execution can be requeued only after the earlier outcome is explicitly confirmed not executed and current evidence still matches; otherwise it stays blocked or moves to stale review.
- The reconciliation reference is stored as supplied and is not externally verified. An operator must verify it through a trusted source before recording a definite outcome. A future live provider adapter could automate that lookup using its idempotency key (`approval:<id>`) or provider request ID. The current mock-only implementation does not promise exactly-once behavior across external APIs.

## Change review map

| Change area | Read first | Focused evidence |
|---|---|---|
| Approval decisions and provider-neutral action execution | [Decision route](app/routes/console.py), [`decide_approval`](app/services/approvals.py) and [`execute_approved`](app/services/execution.py), and the [adapter contract](app/action_provider.py) | [Idempotent decision/retry](tests/test_workflow_approvals.py), [adapter receives reviewed action and stable key](tests/test_workflow_approvals.py), [pending approval stays gated](tests/test_workflow_approvals.py), and [execution uses reviewed evidence](tests/test_workflow_approvals.py) |
| Stale evidence and ambiguous-outcome reconciliation | [Refresh route](app/routes/console.py), [reconciliation route](app/routes/console.py), [`reconcile_approval_execution`](app/services/execution.py), and [freshness checks](app/services/approvals.py) | [Blind retry is blocked](tests/test_workflow_recovery.py), [operator assertions preserve the original execution](tests/test_workflow_recovery.py), [later evidence appends to history](tests/test_workflow_recovery.py), and [conflicting evidence is visible](tests/test_workflow_recovery.py) |
| Recovery queues and exhausted-action retry | [Recovery workspace](app/routes/console.py), [recovery categories](app/recovery.py), and [approval retry route](app/routes/console.py) | [Recovery categories stay separate](tests/test_workflow_recovery.py), [exhausted action requires authenticated recovery](tests/test_workflow_approvals.py), and [uncertain work is prioritized](tests/test_workflow_console.py) |
| Disposable preview versus actual local workflows | [Reviewer walkthrough](docs/REVIEWER_WALKTHROUGH.md), [`scripts/preview.py`](scripts/preview.py), and [`scripts/verify.py`](scripts/verify.py) | [Preview HTTP smoke](tests/test_preview_http.py) and [preview approval remains local](tests/test_workflow_approvals.py). The [verification commands](README.md#verification) distinguish SQLite preview from PostgreSQL checks and the Docker-backed n8n demo. |

Workflow tests are split by lifecycle stage (`test_workflow_intake`, `test_workflow_support`, `test_workflow_approvals`, `test_workflow_recovery`, `test_workflow_console`); the links above point to the relevant file. Preview checks UI and persisted SQLite scenarios, while PostgreSQL concurrency and n8n execution have separate verification commands below.

## Configuration

See `.env.example` and `app/config.py`. `.env` is ignored by Git and Docker build context. Startup rejects an unsupported LLM mode, invalid retry/delay bounds, or a policy map missing any of the five categories; Pydantic reports the invalid setting names in the API logs.

| Setting | Purpose |
| --- | --- |
| `OPERATOR_USERNAME`, `OPERATOR_PASSWORD`, `APP_SECRET` | Operator sign-in and session signing |
| `N8N_WEBHOOK_SECRET` | Internal API authentication; must agree across API and n8n |
| `N8N_ENCRYPTION_KEY` | Stable key for n8n's persisted encrypted state; production requires at least 32 characters |
| `SHOPIFY_WEBHOOK_SECRET`, `SHOPIFY_STORE_DOMAIN` | HMAC secret and single-store allowlist |
| `ORDER_DELAY_HOURS` | Delay threshold, default 48 hours |
| `POPIFY_ENV` | Defaults to production; set `development` only for local use. Production requires non-placeholder secrets at the minimum lengths above and `COOKIE_SECURE=true` |
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | Compose database name and login; password must be URL-safe and set in `.env` |
| `LLM_MODE` | `mock` by default; optional `openai` requires `ALLOW_EXTERNAL_AI=true` |
| `ALLOW_EXTERNAL_AI` | Explicit authorization for external classification; defaults to false |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | Optional Responses API adapter |
| `COOKIE_SECURE` | Set to `true` when served over HTTPS so session cookies use the Secure attribute |
| `TRUSTED_PROXY_CIDRS` | Optional 1–16 canonical proxy CIDRs. Forwarded addresses are accepted only from an exact trusted peer, one header and one valid address; malformed or multi-hop values share one fixed rejection bucket |
| `STORE_POLICIES` | Optional JSON map with all five classification categories |
| `MAX_ACTION_ATTEMPTS`, `MAX_DELIVERY_ATTEMPTS` | Automatic retry budgets, default 3 |
| `RETRY_BASE_SECONDS` | Base backoff, default 30 seconds |
| `MOCK_ACTION_FAILURES`, `MOCK_ACTION_AMBIGUOUS`, `MOCK_RETRY_AFTER_SECONDS` | Controlled mock failure scenarios |

OpenAI classification is constrained to five categories; its draft selection is restricted to safe greeting strings. The application appends trusted order facts and the relevant configured policy. This trades stylistic flexibility for predictable grounding. If the adapter fails, deterministic triage is used. No model can approve or execute an action. Real OpenAI calls remain unverified.

Only when `LLM_MODE=openai`, `ALLOW_EXTERNAL_AI=true`, and a key are configured outside preview mode can the customer message be sent to the OpenAI API. Without all three conditions, support uses local policy; production also rejects unauthorized external mode at startup. The adapter removes common email, phone/number, and URL patterns and sends no order facts or internal policy text. This is best-effort minimization: names and other identifiers may remain, so enable this mode only where external processing is permitted for the data.

For authenticated integration intake, POST a JSON inquiry to `/api/support` with `X-N8N-Secret`. Fields are `message`, `order_ref`, `email`, and an optional stable `request_key`; the response contains the queued case ID and state. The operator form is the preferred manual entry point.

## Verification

Every pull request also runs a `static-checks` CI job: ruff lint and format, mypy on the application modules, a coverage floor, and `pip check`. The operator console exposes `/health` (liveness), `/ready` (database readiness; 503 when the database is unreachable), and a content-free Prometheus text `/metrics` (aggregate counts only, no customer or record data).

```sh
python -m pip install -r requirements-test.lock -e '.[test]'
python -m scripts.verify local                 # behavior suite and workflow exports
python -m scripts.verify preview --port 8002   # disposable UI; stop with Ctrl+C
python -m scripts.verify postgres              # fresh/upgrade migrations and concurrency
python -m scripts.verify demo                  # real local n8n workflow demonstration
python -m scripts.benchmark --count 100        # temporary SQLite service-level benchmark
```

Run `postgres` and `demo` after starting the local Compose stack. The command reports an unavailable Docker daemon or missing required services with exit status 2; a failed check returns its error and stops subsequent checks. It never silently skips a requested check. PostgreSQL checks create and remove only their own disposable schemas. For a separately provisioned disposable PostgreSQL server, set `DATABASE_URL` to that server and run `python -m scripts.verify_migrations` and `python -m scripts.verify_postgres` directly.

The behavior suite uses isolated SQLite, resets state between tests, and tests approval gating, reviewed-action/evidence binding, signature validation, stale events including subsecond source timestamps, grounding, missing flags, CSRF, authentication, pagination, revision-aware recovery filters, exact recovery links, bounded retries, delayed eligibility, exhaustion, append-only ambiguous reconciliation, conflicting evidence, prohibited transitions, scenario replay, history pagination, and requeue after a prior blocker is confirmed not executed. `scripts.verify_migrations` validates a fresh schema and a populated upgrade with an existing reconciliation; `scripts.verify_postgres.py` covers source-row locking, concurrent replacement, duplicate reconciliation, competing assertions, follow-up resolution, and concurrent blocker-resolution/requeue ordering. Both PostgreSQL verifiers use disposable schemas and never clear application tables.

The PostgreSQL concurrency verifier creates its own randomly named temporary schema and removes only that schema afterward. It exercises concurrent webhook retries, duplicate workers, concurrent first inserts/out-of-order updates, repeated approval, repeated execution, and concurrent identical/conflicting reconciliation submissions. It does not clear the application's tables.

The demo exercises actual n8n HTTP triggers, PostgreSQL persistence, authenticated decisions, and mock execution. Importable JSON parsing is a separate check and is not claimed as workflow execution evidence. Current measured results are in [PORTFOLIO.md](PORTFOLIO.md).

To check restart recovery without clearing data: stop only n8n (`docker compose stop n8n`), queue a synthetic order through the guided demo or an existing local fixture, restart the API (`docker compose restart api`), then start n8n (`docker compose start n8n`). The queued delivery should remain visible, and workflow 01 should process it after n8n resumes. The 24 October 2026 check used delivery `restart-b6c57714b2`: it remained queued across the API restart and was processed once after the n8n trigger, creating order 14.

The benchmark defaults to a temporary SQLite database that is deleted on exit. It reports signed-intake acknowledgment latency after commit and sequential targeted worker throughput. It uses an in-process ASGI client, so its figures exclude network latency, n8n scheduling, and concurrent workers. To measure PostgreSQL, run only against a disposable database and explicitly opt in:

```sh
DATABASE_URL='postgresql+psycopg://user:password@localhost:5432/popify_benchmark' \
  python -m scripts.benchmark --count 100 --use-configured-database --confirm-disposable-db
```

This appends uniquely named synthetic records and never deletes database contents. GitHub's Compose job uses its own disposable database for the PostgreSQL measurement.

The concurrent verifier measures signed intake and competing order workers without invoking n8n. Pause scheduled workers first so they do not consume the measured queue. Run it only against a disposable database:

```sh
set -euo pipefail
docker compose stop n8n
docker compose exec -T -e POPIFY_LOAD_TEST_COMMIT="$(git rev-parse HEAD)" api \
  python -m scripts.concurrent_load \
  --confirm-disposable \
  --count 80 \
  --producers 8 \
  --worker-levels 1,2,4,8 \
  --replays 10 \
  --report concurrent-load.log
```

The command fails unless every delivery is persisted and processed once, every processed delivery has a wait timestamp, exact duplicate replays return `200` with the original delivery ID, intake returns only `202`, no unexpected worker status appears, intake p95 stays at or below **500 ms**, receipt-to-processing p95 stays at or below **120 s**, and the configured drain deadline is met. GitHub Actions runs the same command in its disposable stack, retains `concurrent-load.log`, validates the SQLite behavior suite and workflow contracts, and executes the real local n8n workflows, PostgreSQL contention checks, browser checks, PITR and restore drills. It uses mock actions and no Shopify, OpenAI, or provider credentials. `requirements.lock` and `requirements-test.lock` pin the runtime and test dependency closures used by the container and CI.

## Live verification still required

1. Create a Shopify development store and app, subscribe to `orders/create` and `orders/updated`, and obtain its client secret. Set the exact store domain allowlist.
2. Choose a currently supported webhook version in Shopify. `SHOPIFY_API_VERSION` in the example is informational; the subscription controls the actual version.
3. With explicit authorization, expose **only** the FastAPI webhook route via HTTPS. Do not expose the local dashboard or n8n editor.
4. Send a real development-store order event to `/webhooks/shopify/orders`. Check 202 intake, n8n processing, and the matching order. Replay the delivery ID and send an older update to verify safety.
5. For optional OpenAI verification, configure a key, restart the API, and submit representative inquiries. Review categories, uncertainty, policy, and approved mock outcomes. This incurs provider usage and was not performed here.
6. External messaging/refunds/cancellations are not implemented and remain disabled. Connecting a live action adapter requires separate authorization and provider-specific idempotency/reconciliation work.

## Managed operator accounts

See [Managed operator identities](docs/OPERATOR_IDENTITY.md) for account provisioning, role boundaries and session revocation. Production requires managed identity and PostgreSQL; the shared configured login remains for local development and isolated preview only.

Managed administrators can use the operator accounts screen to inspect roles and revoke access; provisioning and password resets use the trusted CLI.

See [Operations and recovery runbook](docs/OPERATIONS.md) for readiness, protected metrics, privacy and restoration procedures.

For a private, mock-only staging configuration, see the staging profile in [the operations runbook](docs/OPERATIONS.md). It is separate from the local demonstration and does not enable live integrations.

## Production-readiness boundary

PoPify is a single-store portfolio demonstration. Local mode supports one configured username/password; production requires managed identities with individual accounts, four roles, revocable sessions and PostgreSQL-backed login budgets. Signed session cookies, CSRF protection and a trusted-proxy address boundary are enforced. MFA, SSO and external identity-provider assurance are not implemented. Worker events and failures appear in application audit history, and PostgreSQL trigger guards reject audit update, delete and truncate operations; a table owner can still alter that guard, so protected database roles, centralized immutable logs, alerts and formal service objectives remain production requirements. CI includes disposable encrypted logical and point-in-time restore exercises, but scheduled offsite backup, independent key custody and measured deployed RPO/RTO are not provided.

Before production, verify managed identity and per-operator authorization, managed secret storage and rotation, encrypted backups with restore drills, centralized logs/metrics/alerts, retention and privacy controls, and store isolation. Before connecting a live commerce or messaging provider, implement a least-privilege provider adapter, provider-specific idempotency and reconciliation, rate-limit handling, sandbox tests, and explicit operator authorization. Real messages, refunds, and cancellations are not implemented.

Official documentation consulted for this implementation:

- [Shopify: Verify webhook deliveries](https://shopify.dev/docs/apps/build/webhooks/verify-deliveries)
- [n8n: Server CLI import, export, and publish](https://docs.n8n.io/hosting/cli-commands/)
- [n8n: Schedule Trigger](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.scheduletrigger/)
- [OpenAI: Structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs) (existing adapter reference)

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Page unavailable | `docker compose ps`; inspect `docker compose logs --tail=50 api` |
| Queued item stays queued | Check recent worker activity and n8n Executions; confirm all three workflows are published and the internal secret agrees |
| n8n webhook returns 404 | Allow startup import/publish to finish; inspect `docker compose logs --tail=80 n8n`; use `/webhook/`, not `/webhook-test/` |
| No updated templates after editing | Rebuild with `docker compose up --build -d api` |
| Login fails | Use operator credentials from the existing `.env`; n8n has a separate owner account |
| CSRF error | Reload the form after a new sign-in, then submit again |
| Exhausted action or delivery | Inspect its timeline and failure type, correct the cause, then use its retry control |
| Ambiguous result | Reconcile the provider state; do not reset or blindly retry |
| n8n encryption-key mismatch | Restore the original configured key; do not rotate it or delete volumes |
| Migration error | Read API startup logs and `schema_migrations`; preserve the database and fix the failing migration |

This is a single-operator local portfolio system. Production identity verification, secret rotation, retention, high-volume worker throughput, multi-store isolation, and real outbound adapters require additional work.

Operational ownership and handover: [single-store mock staging handover](docs/OPERATIONAL_HANDOVER.md) and [release gates](docs/RELEASE_GATES.md).
