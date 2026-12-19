# Operations and recovery runbook

PoPify remains mock-only and single-store. No production deployment is authorized by this repository.

## Operating checks

- GET /live checks application liveness; GET /ready checks order schema access and an active managed admin where applicable. /health retains its existing database health contract. Readiness is not an end-to-end n8n availability assertion.
- GET /api/ops/status requires an authenticated operator and reports counts, oldest queue age, uncertain approvals and recent persisted worker polls. It contains no customer payloads. A stale poll does not prove the n8n process is down. Poll it through a protected monitor, not a public endpoint.
- Alert on sustained 503 responses, stale worker polls (three minutes), queue growth, oldest-item age, database pressure and unresolved ambiguous actions. Proposed pilot objectives: p95 webhook acknowledgement <=500 ms and normal queue waiting <=120 seconds under an agreed representative workload. Measure both independently.
- Acknowledged deliveries must persist. If n8n is interrupted, leave queued records intact, restore connectivity and verify normal processing and audit events. Never blindly replay an uncertain action.
- For backups, run PostgreSQL pg_dump -Fc under a least-privilege backup identity, encrypt archives using managed encryption and retain offsite according to an approved policy. Preserve n8n state, encryption key, workflow exports and application configuration separately. Restore to an isolated database, apply compatible migrations, revoke all restored sessions, rotate credentials as appropriate, and check persisted delivery, approval and execution history before resuming workers. Do not restore over the live database. External actions must remain disabled until provider state is reconciled.
- The CI-only scripts/verify_restore.sh creates a unique temporary database in a disposable Compose stack, dumps the source, restores the archive, compares business record counts and removes only its own restore database/archive. This is a basic logical restore drill, not offsite/PITR evidence. Stop mutating workers during a manual consistency drill.
- New signed webhook deliveries persist an allowlist of order fields used by PoPify. Repeated Shopify identity or signature headers, duplicate JSON properties and nonstandard JSON constants are rejected before persistence. The acknowledgment uses the delivery ID captured in the committed transaction instead of requiring a post-commit database read. Full addresses, line items and unrelated notes are excluded. Historical records and approval snapshots are not rewritten. Email, support text and audit evidence remain personal data; establish retention, access and deletion procedures before real data use. OpenAI requests now set store=false; this does not promise zero provider retention or complete anonymization.
- Before staging, verify managed identity and role changes, login limits with trusted proxy configuration, TLS, private worker access, request timeouts, distributed ingress traffic controls, accessible workflows, restore objectives and workload measurements. Do not expose the local n8n editor. Before real data, approve retention, backup encryption and privacy procedures. Before provider execution, verify provider-specific idempotency and reconciliation. All live actions stay disabled. The mock adapter contract independently enforces the automatic retry budget and treats database-unsafe outcome text as ambiguous; a later operator-authorized retry still requires the existing recovery checks. No real provider adapter is registered.

### Metrics and alert rules

`popify_shopify_webhook_acknowledgment_seconds` measures time in the API through the 202 response for a new signed order delivery after PostgreSQL commit. It includes request processing and database contention; client network and gateway latency require the HTTP workload measurement. Conflict, rejected and duplicate acknowledgments do not dilute this histogram. Use `histogram_quantile(0.95, sum by (le) (rate(popify_shopify_webhook_acknowledgment_seconds_bucket{job="popify-api"}[10m])))` to estimate p95. The alert tests the exact 500 ms bucket instead, and fires if fewer than 95% of the observed acknowledgments met it. A single slow sample can trigger the alert in a quiet period. No acknowledgments means no latency observation; check scrape status, intake errors and queue health independently. A missing scrape target has a separate alert from a configured target that fails to respond. Run `promtool check config deploy/observability/prometheus.yml` and `promtool test rules deploy/observability/alerts.test.yml` to verify local rule evaluation. An approved receiver and actual external delivery remain separate operational requirements.

Scrape `/metrics` only from the private network; never expose it through the public webhook ingress. The Prometheus scrape and alert files in `deploy/observability/` encode the 120-second p95 queue-wait objective. Counters and histograms are per process and reset when the API restarts. The database availability gauge is zero when the aggregate snapshot cannot be collected; queue gauges are omitted in that case, never reported as an empty queue. The database metrics alert fires after one minute of unavailable snapshots. The eligible queue age and due-item gauges use the same retry eligibility rules as the Operations screen, with zero age for an empty eligible queue. The overdue alert fires when eligible work remains at or above 120 seconds for one minute, even if no worker starts work and the p95 histogram receives no new samples. Future retries are excluded until due. Worker attention gauges use persisted poll events (including idle polls); they distinguish absent/stale polls at the existing 180-second threshold from a recent failed poll. Preview suppresses worker alerts. Worker status uses a single database statement to collect the last poll, success and failure; a timestamp in the future is not evidence of recent worker health. Request method labels and structured request logs use a fixed allowlist, with unknown tokens mapped to OTHER. Exhausted queues, unresolved started executions and uncertain outcomes have separate aggregate signals. These rules require a private Prometheus scrape and separately authorized alert routing.

### Wake-up dispatch

Wake-up dispatch is disabled by default (`N8N_DISPATCH_ENABLED=false`). When enabled, the API posts a best-effort notice to the existing n8n webhook after durable enqueue. A failed POST is logged as `workflow_dispatch_failed` and never changes the response or rolls back the enqueue. Polling remains the durable path; the notice only shortens wake-up latency. At most one notice is scheduled per workflow every two seconds per process, and no second notice is scheduled while one is pending or running. An abandoned pending notice can be replaced after 30 seconds; its old background callback becomes a no-op. External AI support stays on its original scheduled cadence. The asynchronous HTTP notice has a total two-second deadline, does not download the workflow response body, follow redirects or inherit proxy settings, and releases its per-workflow slot on failure or cancellation. The aggregate dispatch attempt counter records successful and failed HTTP notices, not business execution outcomes. An alert observes increases in failed notices; inspect connectivity and verify scheduled recovery rather than replaying an action. The disposable interruption exercise enables dispatch while n8n is stopped and checks a failed notice plus durable intake and scheduled recovery. A separate sustained-dispatch CI profile uses the same 84 synthetic items and latency gates as the polling-only sustained profile, and requires successful HTTP wake-ups for both queues; it reports aggregate notice outcomes separately from worker outcomes. The original four profiles explicitly require dispatch disabled.

## Single-replica constraint

Several protections live in the API process itself and are correct only while exactly one API instance serves traffic:

- The legacy local-mode login rate limiter (`app/routes/accounts.py`) keeps its failure windows in process memory.
- `RequestBodyLimitMiddleware` (`app/security.py`) bounds concurrent mutations and sign-ins with in-process semaphores.
- The `/metrics` counters in `app/metrics.py` count this process's requests only; per-process exposition is normal for Prometheus, but a naive aggregate across replicas must not sum in-process semaphores.

The managed identity login budget already lives in the shared `login_buckets` table, so replicas share one login limit rather than each enforcing its own. Only the legacy local-mode login limiter and the in-process mutation caps remain process-local: pin the legacy local mode to a single instance (or one load-balancer affinity target), and move those mutation caps to shared storage (for example Redis) before scaling `api` horizontally.

## Ingress and interruption verification

The example deploy/public-webhook.nginx.conf serves TLS on 8443 and exposes only the signed order webhook. Its IP and global limits are provisional and must be tuned to verified traffic and trusted proxy configuration. All console/internal routes return 404 at this public boundary. Use a separate private HTTPS operator ingress with identity controls, never expose n8n's editor, and set `TRUSTED_PROXY_CIDRS` only to the exact gateway network. The application honors one `X-Forwarded-For` address only when the direct peer belongs to that allowlist; a missing, repeated, malformed, unspecified or multi-hop forwarded chain falls into one fixed login-budget bucket. The example gateways overwrite the header with `$remote_addr`, so a client cannot append an untrusted value. Revalidate this boundary whenever the ingress topology changes. Use trusted real certificates in actual staging. Do not use the generated CI certificate or expose the Compose API port publicly. App mutation concurrency is capped per process and body reads have a 15-second deadline; edge controls still matter for multiple processes and slow connections.

CI runs an isolated ingress smoke test (including a bounded synthetic request burst), pauses n8n and restarts the API with a durable queued record, observes scheduled recovery, interrupts the database, checks liveness/readiness, and restores a disposable dump. It also runs Chromium/axe against the isolated synthetic preview, gating selected structural rules and retaining the complete automated violation report. Review the full report; manually verify screen readers, focus order, contrast, role-specific workflows, zoom and keyboard completion. Automated reports are not accessibility conformance certification.

For service-level measurements, use `scripts.concurrent_load` for eight concurrent signed producers, exact duplicate replay and a `1,2,4,8` competing-worker curve against disposable PostgreSQL. It reports intake and worker-call percentiles, receipt-to-processing latency, drain time and throughput, and fails unless every delivery and order is persisted, every processed delivery has a wait timestamp, each replay returns the original delivery ID, intake p95 stays at or below 500 ms, queue completion p95 stays at or below 120 seconds and the configured drain deadline is met. It deliberately does not invoke n8n or a provider. Use the scheduled interruption exercise for recovery duration that includes the deliberate outage. Neither substitutes for sustained production network traffic. Before increasing worker concurrency or batches, measure approved arrival rates, p95 queue age, retry traffic, backlog drain, query plans and database saturation.

Run `python -m scripts.privacy_inventory --older-than-days 90` from the authorized deployment terminal to obtain a read-only aggregate retention inventory. The age threshold only controls reporting. The `aged_evidence` section splits older deliveries by whether a processed audit links to a surviving order in the same store, and older support cases by their deepest recorded evidence: reconciliation, execution, approval, or no recorded approval. The cohorts count subjects once across revisions. Missing links require investigation, and replay keys or other evidence can still require preservation. Review retention and replay obligations before any separately authorized deletion. PostgreSQL counts come from one read-only repeatable-read snapshot with five-second statement and two-second lock bounds for the aggregate queries. If the snapshot is unavailable, the command exits 2 without a partial report. Container Uvicorn access logs are disabled because the application records sanitized route templates, status, duration and correlation IDs; review gateway/error logs separately.

The ingress smoke check prints only expected and actual HTTP status codes and aggregate burst status counts. Example TLS keys are generated for disposable CI only. Keep the public ingress and operator ingress separate.

The production-configuration PostgreSQL verifier uses a disposable schema, managed accounts and an HTTPS in-process TestClient. It verifies secure-cookie attributes, role enforcement, attributable support triage and approval, mock execution, readiness and revocation without performing a real TLS deployment. The separate ingress smoke test verifies local TLS termination. CI browser checks now gate contrast and inline-link distinguishability in addition to the selected structural rules after review of the observed axe report.

The Operations screen and protected API distinguish due items, future retries, exhausted work and unresolved provider outcomes. Worker state distinguishes stale polls from a recent failed poll; preview intentionally disables worker alarms. `python -m scripts.check_operations` emits aggregate JSON and exits 0 for healthy, 1 for attention, 2 for unavailable. Configure a trusted scheduler to collect exit codes and route changes to an approved alert destination; no external notification is sent by default. Initial eligible queue age threshold is 120 seconds; worker poll staleness is 180 seconds. These are proposed operating thresholds, not measured SLAs.

The scheduled-workload verifier submits four signed synthetic orders at 35-second intervals over HTTP, retries each delivery and support intake idempotently, waits for real scheduled n8n processing, and checks a delayed-order exception remains pending. It reports acknowledgment latency, order and support queue p50/p95/max, elapsed time and observed completion rate. A 420-second drain guard prevents unbounded CI; this is a low-rate scheduling exercise, not a saturation or merchant workload test. The restore drill compares record-content digests in its small quiescent database, checks session restoration and removes restored sessions/login buckets only in the isolated target, measuring elapsed time. No digest or record content is printed.

## Private mock-only staging profile

The optional `deploy/staging.compose.yml` overlay requires a current Compose release supporting `!reset`. It removes API/n8n host port mappings, keeps PostgreSQL private, enforces managed identities, secure cookies and mock-only operation, and exposes only the operator TLS gateway on port 8444. `POPIFY_STAGING_OPERATOR_BIND` defaults to `127.0.0.1`; change it only on an authorized isolated host whose approved private interface preserves distinct client source addresses. A generic SSH tunnel normally presents every remote client as loopback, so it must not be treated as per-operator isolation. Provision the `.env` with unique random app, worker, PostgreSQL and n8n encryption secrets; supply `POPIFY_STAGING_TLS_DIR` with `tls.crt` and `tls.key` from your approved certificate authority. Run `docker compose -f docker-compose.yml -f deploy/staging.compose.yml up --build -d` only on an authorized isolated host. Use the trusted CLI to provision an administrator, check `/ready`, and verify private networking before granting access. The profile disables Shopify intake and external AI and does not enable live actions. The operator plane uses a fixed private subnet and sets `TRUSTED_PROXY_CIDRS=172.28.10.0/24`; the gateway overwrites `X-Forwarded-For` with the direct client address. Access remotely only via approved private networking; do not publish the gateway or use CI certificates outside CI. CI exercises actual HTTPS with a disposable trusted certificate, role denial, cookie attributes, session revocation, route isolation and port bindings. Focused application tests exercise trusted-proxy header parsing and managed-login isolation; CI does not simulate distinct external source addresses, so a deployed ingress must verify that isolation in its own network topology. This is not evidence of an external staging deployment.

The production-configuration PostgreSQL verifier also exercises ambiguous outcomes, denied blind retry, duplicate reconciliation, reviewer-attributed nonexecution assertion, fresh human approval and delayed transient retry through the actual HTTP contracts. A previously persisted started execution is converted to an explicit ambiguous outcome and never redispatched by the worker. The tests use synthetic mock outcomes, not actual provider submissions.

Migration 0011 installs always-enabled row and statement triggers that reject `audit_events` updates, deletes and truncation with SQLSTATE `55000`. The fresh and populated upgrade checks insert an audit row, attempt every supported mutation path, and verify that the original row remains. This blocks ordinary application and accidental SQL mutation at the storage layer. A table owner or superuser can still disable the trigger or alter the table, so this is not cryptographic non-repudiation; separate runtime roles, protected backups, external immutable logs and independent security review remain release gates.

For an authorized host, `bash scripts/backup_encrypted.sh VERIFIED_RECIPIENT_FINGERPRINT /approved/private/path/backup.gpg` streams a custom-format PostgreSQL dump into GPG encryption and publishes the encrypted file without overwriting an existing backup. Confirm the recipient fingerprint independently, protect the recipient private key outside the host, and use an appropriately restricted database backup identity; the supplied Compose helper uses the configured database container account. No upload is performed. Use `COMPOSE_FILE` for an approved overlay. CI generates an ephemeral recipient, verifies no-clobber behavior, decrypts into an isolated restore target, compares record content and revokes restored sessions. Production restore, offsite transfer, key recovery, n8n state backup and approved retention schedules are separate operational gates.

Login processing has its own per-process four-request concurrency budget within the global mutation cap. Signed webhook database work runs in the synchronous worker pool rather than blocking the ASGI event loop. These limits are defense-in-depth, not a replacement for a trusted ingress and capacity testing. CI runs once per PR update and on main pushes (plus manual dispatch) instead of duplicating every feature-branch push.

The PostgreSQL interruption exercise now tests a signed intake request during the outage (503 with Retry-After, no acknowledgement, responsive liveness) and replays the same synthetic request after recovery (one durable delivery and order, duplicate-safe processing). The private staging job additionally exercises managed administrator and auditor browser journeys and scans their screens with axe. The scanner context bypasses the disposable certificate and CSP solely for instrumentation; the preceding HTTPS smoke test independently validates certificate trust and CSP headers.

For scheduled alert routing use `python -m scripts.check_operations --state-file /private/monitor/popify.json --repeat-seconds 900`. The state directory must be owned by the monitor account and private; each environment needs a separate state file. The command atomically records opened, resolved and reminder transitions, while an unavailable database does not falsely resolve outstanding business alerts. The state contains only bounded alert codes and timestamps. Route transitions (not every poll) to an approved notification destination and alert on monitor failure/absence through the scheduler itself. The command emits no external notification and makes no claim about delivered alerts.

A measured four-order workload on the single-item schedule (CI run 45942903311) completed eight order/support items in 288.858 seconds (1.662 combined completions/min), with actual HTTP acknowledgment p95 8.821 ms, order queue p95 133.218 s and support queue p95 47.327 s. Order p95 exceeded the proposed 120-second target. The n8n order workflow now requests three due deliveries per poll, with a bounded API range 1–5 and a seven-second between-item budget; the legacy no-parameter call remains single-item. Each item commits and releases its lock separately; failed items retain backoff. Re-run the same synthetic workload and compare actual measurements. The small order workload now gates its observed p95 at 120 seconds; this is not a sustained production SLA. The support schedule remains unchanged pending representative evidence.

CI separates the real scheduled workload into a dedicated job and uploads its measured output, so a queue-performance failure cannot prevent interruption or encrypted-restore checks from running. Database migrations are serialized with a PostgreSQL transaction advisory lock before creating the migration ledger; the verification suite exercises two competing migrators on a fresh isolated schema. This is startup race protection, not authorization for concurrent production deployment or schema rollback.

Run 45943883804 verified order batching (order p95 51.231s, support p95 166.858s, HTTP acknowledgement p95 13.369ms). Support batching now uses the same bounded per-item transaction helper, only in mock mode; external AI remains single-item. CI extends the workload to 12 paired orders/inquiries over 25-second arrival intervals and measures observed peak backlog, end-to-end latency and both queue p95s. Proposed synthetic gates: <=120s for each queue and <=500ms acknowledgement. This is not a merchant load model or a production SLA.

### n8n state recovery
For an approved maintenance window, stop n8n cleanly and run `bash scripts/backup_n8n_encrypted.sh VERIFIED_RECIPIENT_FINGERPRINT /private/path/n8n.gpg`. Preserve the exact n8n image version and matching encryption key separately; do not restart n8n while archiving. This copies the stopped SQLite state, workflow publication marker and other n8n files into an encrypted no-clobber archive. Do not restore over the original volume. The disposable CI drill restores to a newly named volume, compares database/marker digests, verifies the running container uses the restored volume, checks a durable queued order is processed by the actual schedule, and confirms the original volume is unchanged. Before any operational restore, stop external actions, independently validate archive provenance, align business database and n8n state recovery points, rotate/revoke restored operator sessions and verify workflow/credential configuration. The drill does not prove recovery of live credentials, external storage or offsite key availability. Configure n8n execution pruning at seven days / 10,000 records as a conservative starting point; business audit history remains in PostgreSQL. Review retention with the approved data policy.

Queue counts now use a single aggregate statement per queue so concurrent enqueue/drain cannot produce negative scheduled counts; the Operations screen separates human review backlog from automatic work and timestamps observations. Delivery failure accounting rechecks the retry state after rollback, preventing a competing worker's recorded attempt from being consumed a second time. Unexpected production request errors return a generic correlation-ID-bearing response, log only an error type and correlation ID, and advise checking recorded state before retry; development retains tracebacks for debugging. Monitor the structured unexpected_request_failure event via the approved log collector; never log raw customer payloads.

For reliable local handoff to a notification relay, prefer `python -m scripts.check_operations --outbox-file /private/monitor/outbox.json`. The pending_events array is durable across process restarts and contains event_id, transition, code and timestamps; repeated polling returns unacknowledged events. Only after the approved relay confirms delivery, acknowledge each event with `python -m scripts.check_operations --outbox-file /private/monitor/outbox.json --ack-event EVENT_ID`. Acknowledgement is idempotent and independent of database availability. The relay must deduplicate by event_id (at-least-once handoff, not exactly-once delivery). A full 500-event outbox fails visibly without discarding events; monitor exit 2 and intervene. The relay can use `python -m scripts.check_operations --outbox-file /private/monitor/outbox.json --list-pending` to retrieve existing pending events without a database connection or snapshot update, even while the outbox is full. This read-only listing exits 1 if events remain, 0 if empty, and 2 if state cannot be read. Deliver and acknowledge existing IDs before resuming normal polling; never delete the outbox to clear an alert. Use a private persistent directory and a single designated relay. Existing --state-file mode remains compatible but is not durable delivery handoff. External destination, routing and acceptance remain unverified. Operations now displays last successful and failed worker activity separately from the last poll.

Store allowlists are canonicalized to a single valid myshopify.com DNS hostname; malformed signed host headers are rejected. If a support reference and email match multiple order records in the configured store, triage returns no matching facts and requires human verification instead of choosing an arbitrary order. PostgreSQL recovery additionally compares schema migration history, session/login-bucket content and sequence state before removing restored session and login-budget rows. The hosted Ubuntu 24.04 browser jobs install pinned Chromium without updating unrelated system package repositories; actual browser launch remains mandatory. Local environments may need Playwright system dependencies installed separately.

Readiness validates mapped columns using zero-row queries and active administrator availability where managed identity is enabled. A partial schema cannot be reported ready simply because primary-key columns exist. The public-ingress CI harness now uses a trusted disposable certificate with localhost SAN, performs signed intake and duplicate replay through TLS, and verifies exactly one persisted delivery before exercising malformed/oversized and rate-limited traffic. The public gateway remains an example boundary, not an authorized public deployment.

The private staging profile separates the PostgreSQL data plane, internal n8n worker plane and operator gateway plane. The API is the only service attached to all three. CI inspects actual container network membership and verifies that n8n can resolve the API but cannot resolve the database. This is defense in depth; do not expose or connect these networks to an unapproved host. The restored n8n exercise now also submits an idempotent synthetic support inquiry against the restored delayed order, verifies the support and exception schedules create unique pending approvals, and proves no mock or external action executes without approval.

The verified 2895765 baseline (run 45945917584) measured 12 pairs at 25s arrivals: order p95 56.852s, support p95 47.817s, receipt-to-draft p95 104.908s, 4.356 combined completions/min. Scheduled CI now runs independent steady and overload profiles: 12 pairs at 25s and 18 pairs at 10s respectively. The overload arrival rate intentionally exceeds the nominal three orders/minute; require observed backlog growth, eventual complete drainage within 540s, no duplicate or unapproved actions, and HTTP ack p95 <=500ms. The steady profile retains both 120s queue gates. Record actual backlog samples and drain time, not a production capacity claim.

Disposable encrypted restore drills now import the ephemeral synthetic secret key into a distinct recovery keyring, confirm that an empty keyring cannot decrypt, reject truncated ciphertext, and complete GPG integrity verification before restoring to isolated targets. Backup publication uses GNU ln -T for atomic no-clobber semantics even when the requested output is a directory. These scripts target Linux hosts with GNU coreutils; set COMPOSE_FILE to the approved profile where applicable. Do not export a real secret key with the CI helper. Actual custodian recovery, archive authenticity/provenance, independent storage, and approved host-loss RPO/RTO still require separate evidence.

Run `python -m scripts.privacy_inventory --older-than-days 30` for a count-only inventory including execution/reconciliation evidence and expired authentication artifacts. Run `python -m scripts.prune_identity` for a dry run; `--apply` deletes only expired session hashes and expired login-rate buckets under the login/account-management lock. Active sessions, accounts, business records and audit history are untouched. Schedule only on an approved host. Business retention/deletion remains policy-gated because orders, support cases, approval snapshots, replay keys and reconciliation evidence are linked.

The monitor now reports handoff status, pending event count and oldest pending age. Exit 1 also means undelivered events remain even when business conditions are healthy; exit 2 indicates unavailable monitoring or invalid state. The live Compose outage drill verifies durable opening, deduplication, acknowledgement without PostgreSQL, and a distinct resolution event after recovery. External notification delivery is still an independent gate.

### Scheduled overload baseline and bounded capacity increment
Run 45949788298 (c9ec4f0) passed all seven jobs. Steady 24-item p95s: order 57.804s, support 47.816s, end-to-end 105.814s, HTTP ack 16.626ms. Overload 36 items at 10s arrivals: order p95 192.491s, support 47.805s, end-to-end 240.497s, HTTP ack 17.880ms, peak order backlog 11, support backlog 3, 391.613s total, 220.632s from last order submission to full downstream drain, 5.516 combined completions/min. No queued backlog remained and no unapproved actions executed. Increase both mock scheduled batch requests from three to five (existing API maximum), without increasing concurrency or changing the one-minute schedule. External AI remains single-item. The existing steady gates remain; the comparable overload profile adds a provisional order p95 regression gate of 180s, retaining the 540s complete drainage deadline. The arrival rate is still above nominal capacity; do not interpret this as a saturation or production SLA. Review exact-head measured results before claiming improvement.

A repeated signed delivery ID now returns 200 only when the canonical store, topic and minimized order input match the persisted record (and event IDs agree when both are present). Conflicting reuse returns 409 and records a content-free audit event; the original record is unchanged, including the concurrent-insert fallback. Exact duplicate acknowledgements remain compatible. This is local input integrity, not a claim about Shopify's externally verified retry semantics.

Managed private staging Chromium now exercises all four operator roles, actual scheduled support triage, support's denied approval request, reviewer rejection and approval, actual scheduled mock execution and durable audit attribution. CSP stays enabled for app interactions; axe is evaluated through the test browser's DevTools instrumentation. CI checks the saved case/approval/execution records, including no execution for rejected work. The support form explains that only reviewers or administrators can decide. Queue tables explicitly declare column headers for assistive technology. Manual screen-reader review remains a release gate.

Monitoring now distinguishes persisted execution attempts without terminal outcomes (critical; never blindly replay) from approvals requiring reconciliation, and alerts when pending human review exceeds HUMAN_REVIEW_ALERT_SECONDS (default 86400, provisional, tune with the operator). Counts are separate so operators should not sum them as unique cases. No customer payloads or execution identifiers are exposed in the operational snapshot. Do not interpret the human-review threshold as a worker latency SLA or an instruction to bypass approval.

Managed PostgreSQL readiness now requires the exact bundled migration ledger in addition to mapped columns and an enabled administrator. The startup migrator accepts only a contiguous prefix of the bundled ordered migrations; unknown newer versions and gaps fail before applying SQL. This is a compatibility guard, not schema checksum or drift detection. CI uses actual migrations for the managed identity verifier, explicitly tests missing ledger entries and newer/gapped ledgers, and runs two concurrent five-item workers against nine orders and nine support cases. A rollback to an older image after a schema change now fails closed; recover to a separately verified compatible schema instead of deleting ledger rows.

Encrypted backup publication now synchronizes the private ciphertext file and destination directory before reporting success, using a no-clobber hard link on the same filesystem. Python 3 is required on the trusted backup host. A post-publication filesystem error must be investigated; do not overwrite the destination or assume the archive is durable. CI encrypts using a public-only keyring, checks that the backup keyring and an unrelated recovery key cannot decrypt, and rejects both truncated and modified ciphertext before restoration. This tests cryptographic integrity, not sender provenance or actual offsite custody.

For a separately approved, stopped and isolated PostgreSQL recovery database named `popify_restore_...`, run `sh scripts/invalidate_restored_identity.sh --confirm-isolated-restore SOURCE_DB RESTORED_DB` from a trusted PostgreSQL environment with the intended database account configured in POSTGRES_USER. It rejects source-as-target and non-recovery names, uses one transaction and clears restored sessions and login budgets without changing accounts or audits. Keep API and workers stopped until invalidation, credential review, migration compatibility, backup provenance and provider reconciliation are verified. Naming alone cannot establish physical isolation; the operator must verify the actual server and target before use. CI uses the same script, exercises repeat invalidation, and checks business and audit content after invalidation.

A reference local relay is available: `python -m scripts.relay_alerts --outbox-file /private/monitor/outbox.json --receipt-dir /private/monitor/receipts --limit 100`. Create a private (0700) receipt directory first. It writes one durable JSON receipt per event ID, verifies identical replays, and acknowledges only after the receipt is synchronized. If the process stops between receipt and acknowledgement, the next invocation verifies the existing receipt and acknowledges the same ID; conflicting receipts fail closed. It stops on the first delivery failure and leaves the remaining events pending. This is a local reference receiver, not a notification service. Retain and prune receipts only according to an approved policy that preserves deduplication across the retry horizon. For an external relay, implement an approved receiver contract with equivalent durable receipt and deduplication semantics; exercise actual notification and escalation before release.

The disposable interruption drill now queues two independent support inquiries through the authenticated integration API while n8n is stopped, replays their request IDs, verifies both survive an API restart without premature processing, then measures actual scheduled support receipt-to-draft recovery alongside order recovery. The inquiries have no matched order, produce unique pending human approvals and execute no actions. The database interruption drill also tests concurrent support and signed intake failure, responsive liveness, safe 503s and exactly-once replay after recovery while n8n remains stopped. These synthetic exercises measure recovery in CI, not operational RTO.

Order and support worker transactions now set a three-second PostgreSQL lock wait limit. A database operational or pool timeout rolls back the current item and returns the existing sanitized retryable 503; it does not consume a business-record attempt. Previously committed batch items remain durable. The next scheduled poll can resume the pending item once contention clears. The lock limit is per lock acquisition, not a hard end-to-end execution or provider timeout. CI deliberately holds order and approval locks to verify timeout, rollback, recovery and unique pending approvals. Existing business-data failures retain their bounded backoff and manual recovery semantics.

Signed order intake (including deliveries without event IDs and the transaction after a uniqueness conflict) and support inquiry intake use the same transaction-local lock bound. On contention, retry the original delivery or request key after the sanitized 503; no receipt or inquiry is acknowledged before its transaction commits. The disposable PostgreSQL verifier holds the actual intake table locks, checks SQLSTATE 55P03 and safe HTTP responses, then verifies a single persisted record after retry and replay. This is a per-lock bound, not a hard HTTP latency deadline.

Delayed-order scanning now claims up to 100 eligible rows with PostgreSQL SKIP LOCKED and counts only approvals inserted by that scan, not unrelated changes to the global approval count. It skips orders concurrently being updated and revisits them on later polls. Existing evidence freshness and human review remain mandatory. The scan is separated from action execution in app/workers.py; CI exercises concurrent scanning, a concurrent fulfillment update and exact insert counts.

Based on the measured mixed support backlog, mock support now has an additional n8n schedule at second 30 of each minute. The regular one-minute and manual triggers retain their existing route. The additional trigger calls the same bounded triage endpoint with mock_only=true, which performs no work when external AI mode is configured. This preserves the existing external AI schedule. The expanded workload matrix includes an 84-item sustained mixed stream; see RELEASE_GATES.md for provisional thresholds. If the new cadence regresses stability, restore the prior reviewed workflow JSON through the existing versioned workflow import path; preserve PostgreSQL and n8n volumes, pending work and human approval records.

The private staging API runs with a numeric non-root UID/GID, read-only container filesystem, dropped capabilities, no-new-privileges and a bounded temporary filesystem. CI inspects the actual process and then runs existing TLS, database and browser journeys. This runtime profile applies to staging only; it does not change local development or replace host hardening. The Operations view now shows seconds until the next scheduled retry and a sanitized database contention failure reason. A PostgreSQL lock timeout records a failed poll when the database is still reachable, while the HTTP request remains retryable and the business attempt budget is preserved.

The monitor accepts --max-unacknowledged-seconds (default 900). A normal polling invocation exits 2 when the oldest pending handoff reaches that threshold, even if the business snapshot is healthy. The database-independent listing still exits 1 for pending work and reports the overdue handoff state so relays can drain it. Set the threshold and independent escalation path with the operations owner; this is a local signal, not proof of notification delivery.

The n8n backup now captures the stopped container's lifecycle timestamps and restart count, verifies the same container remains stopped and no running container uses the source volume before and after capture, and refuses publication if that evidence changes. These checks supplement, rather than replace, exclusive operator-controlled maintenance (a separate unauthorized container could still write and exit between checks). The disposable restore drill rejects backup while n8n runs, compares a digest of all regular files in the stopped volume, checks SQLite integrity on isolated temporary copies including any stopped WAL/journal, never modifying the source or restored volume, and resumes actual schedules. PostgreSQL recovery also compares each public sequence's last_value and is_called, without advancing the source sequences.

The Docker-specific public and private gateway configurations use Docker's embedded DNS resolver and a dynamically resolved upstream so API recreation does not require a gateway restart. The staging drill stops and recreates the API, verifies the gateway fails closed while the API is absent, then verifies readiness and default-deny ingress without restarting the gateway. Actual host topology and DNS behavior remain deployment review items. The n8n recovery drill deliberately starts the stopped CI source before verifying running-volume rejection, then stops it before archive creation.

Technical n8n execution metadata retention is configurable within the existing maximums: N8N_EXECUTION_RETENTION_HOURS (1–168, default 168) and N8N_EXECUTION_RETENTION_COUNT (100–10000, default 10000). Startup validates these values and requires pruning before workflow import or scheduling. These settings do not authorize deletion of PostgreSQL business records, audit evidence or encrypted backups. Error execution payload retention remains disabled. Review the reduced troubleshooting window with the operations owner before shortening it; n8n pruning is asynchronous and not an immediate deletion guarantee.

Monitor state, lock files and local receipt directories must now be owned by the current scheduler account with no group/other access (directories 0700, files 0600). Symlinks and nonregular files are rejected; a FIFO cannot hang a file open. Use an existing trusted private directory and ensure parent paths are not writable by other accounts. A previously shared state location must be moved under approved maintenance, preserving existing event IDs and receipts. The writer refuses oversized state before atomic publication rather than creating an unreadable outbox. CI exercises insecure permissions, nonregular locks, oversize rejection and the actual outage relay with private state. This does not replace the independent external escalation path.

The private mock staging network now separates the host-facing ingress plane (gateway only) from three internal planes shared by the API and their respective database, n8n or operator-gateway peer. API and n8n have no ordinary external network attachment; CI inspects actual network membership and Docker internal flags and checks the API has no IPv4 default route. The gateway remains loopback-bound. This is defense in depth for mock staging, not a general host firewall or guarantee against a compromised host. Approved live integrations require a separate reviewed egress design; do not attach an external network simply to make a provider call succeed.

Stateful operational checks take a separate owner-only `.poll.lock` before collecting a database snapshot. An overlapping scheduled poll exits 2 without collecting or publishing; retry at the next interval. The relay lists and acknowledges through the independent `.lock`, so it can continue while a poll is collecting a snapshot. State-file lock contention is bounded to two seconds before returning an unavailable status. Do not delete active lock files; inspect the owning process and retry. A JSON `null` state is treated as corruption, not an empty outbox; preserve the file for investigation.

### Durable relay retry and approved receiver contract

The host-side `python -m scripts.relay_alerts --outbox-file PRIVATE/outbox.json --receipt-dir PRIVATE/receipts` command serializes relay processes and persists the head event's attempt and next retry before delivery. Transient failures back off from five seconds to at most five minutes, preserving order and the event ID across process restarts. Conflicting or rejected receipts block the head until the operator corrects the receiver and supplies `--retry-blocked`. Exit 2 indicates a failed, blocked, or overdue handoff; route it via an independent approved escalation channel. Keep retry and lock files with their corresponding outbox; do not edit them to clear alarms.

An optional host-side HTTPS receiver requires an explicitly approved URL, private owner-only bearer token file, and `--confirm-approved-receiver`. Use `--https-url https://APPROVED_HOST/alerts --receiver-token-file PRIVATE/token --confirm-approved-receiver` only after receiver approval; optionally specify the approved CA with `--ca-file`. The receiver must durably store immutable event IDs and canonical JSON bytes, returning HTTP 200 or 201 with a bounded Content-Length JSON receipt containing exactly the original `event_id` and SHA-256 of the request bytes (`sha256`). Retries use the same Idempotency-Key, and no redirect is followed. The receiver must deduplicate even after an ambiguous connection failure; HTTP success alone does not acknowledge the outbox. Keep the relay outside the internal application network; do not enable general API egress. No external receiver is configured by default. Synthetic receiver tests are not evidence of deployed external delivery or staffed escalation.

### Encrypted archive custody

On an authorized host, create ciphertext with the existing public-only GPG backup keyring. Mount the approved independent offsite destination with owner-only directory and file permissions, then run `python3 -m scripts.archive_custody copy PRIVATE/backup.gpg APPROVED_MOUNT --confirm-approved-target`. The default requires a distinct filesystem device and refuses overwrite; the copy is streamed, synchronized, read back and verified before publishing an immutable manifest. A retry can complete publication after interruption only if the existing ciphertext and receipt match exactly. Do not treat different device IDs as evidence of independent site or account custody. Use an approved encrypted transport, separate access controls and immutable storage where supported; the command itself makes no network connection.

Record the returned SHA-256, archive identity, backup capture time, revision, matching n8n encryption-key custody and restore authorization separately with the recovery custodian. Before decrypting a trusted, immutable recovery copy, run `python3 -m scripts.archive_custody verify APPROVED_MOUNT/backup.gpg --expected-sha256 INDEPENDENTLY_RECORDED_DIGEST`. An unsigned manifest detects corruption but cannot authenticate a malicious replacement of both files. Verify GPG decryption with the separately held recovery key and restore to an isolated target. Never store recovery private keys alongside backups. The read-only `inventory APPROVED_MOUNT --older-than-days 90` reports verified, incomplete/invalid and aged receipts without deleting records; receipt age is not backup capture age or a retention recommendation. Establish approved retention, immutable remote storage and separate key custody before using real data.

The disposable Compose drills now copy the PostgreSQL and n8n ciphertext into a separate temporary custody directory, verify an idempotent replay, remove the original local archive and restore from the verified copy with an independent keyring. This is same-host simulation, not a real offsite service or host-loss/PITR result. The source database and volume remain intact.

### PostgreSQL point-in-time recovery capability

The dedicated `postgres-pitr` CI job runs `scripts/verify_pitr.sh` against a uniquely named network-isolated PostgreSQL 16 container, separate from the normal Compose stack. It applies the real schema migrations, verifies a physical base backup using pg_verifybackup, creates a named WAL restore point between committed synthetic mutations, and archives the required WAL. The base backup and WAL are encrypted together with a public-only keyring, then copied through the custody workflow. The drill removes its disposable source and plaintext staging volumes, restores with the independent recovery key to a new volume, recovers to the named target, checks pre-target delivery and audit records while excluding post-target changes, and revokes restored authentication. The measured duration covers the isolated recovery portion only.

This establishes a reproducible candidate PITR exercise when its CI job passes. It is not a production WAL archiver: plaintext WAL staging is allowed only in the isolated synthetic exercise. An actual deployment needs an approved continuous encrypted WAL archive pipeline, independent durable storage, timeline and base-backup cataloging, monitored archive freshness/failures, disk-pressure alarms, tested retention of complete WAL chains, secure transport, least-privilege backup identity and independently held key material. Never enable the CI-only trust authentication or mount its temporary recovery configuration into the application stack. Choose the actual recovery target from recorded incident evidence and reconcile external state before reconnecting workflows.

The host monitor, API readiness probe and private metrics scrape share a PostgreSQL read-only repeatable-read transaction so each observes a consistent database snapshot. Individual statements time out after five seconds and lock waits after two seconds; unavailable host-monitor snapshots retain existing business alerts. During database contention readiness returns 503 and metrics retains process gauges with database availability set to zero, without emitting misleading empty queue gauges. The disposable PostgreSQL verifier checks both recovery paths under real relation locks. These are per-statement and per-lock limits, not a total scrape deadline. Corrupt or duplicate JSON fields, unknown event fields and invalid transitions fail closed without rewriting the outbox. The optional HTTPS relay projects only the known alert code, static severity, transition, event ID and observation timestamp; local message/action strings and arbitrary state fields never enter the request. Configure the receiver's runbook lookup by alert code. A real loopback TLS fixture exercises connection loss after durable receipt, replay with identical bytes, untrusted certificate rejection and the restricted payload. No external destination is contacted by this test.

### Continuous encrypted WAL custody candidate

The optional `deploy/postgres-wal.Dockerfile` adds Python and GPG to PostgreSQL 16 for `python3 -m scripts.wal_archive archive "%p" "%f" PRIVATE_WAL_MOUNT VERIFIED_RECIPIENT_FINGERPRINT`. Configure a dedicated owner-only mounted archive root per database cluster, a public-only GPG keyring and a verified recipient; the archive command returns success only after encrypted bytes and a private receipt are synchronized and atomically published. Replays verify the source hash and existing ciphertext, and conflicts fail without overwrite. A new recipient affects new segments only; retain old recovery keys and their catalog entries. A separately held ciphertext digest is required for the no-clobber isolated restore command. Never treat an unsigned receipt as independent authenticity evidence. Monitor `pg_stat_archiver`, archive lag, unarchived WAL and disk space; a failed archive command deliberately leaves PostgreSQL responsible for retrying. Do not configure this candidate on a live host until storage permissions, mount identity, GPG custody and WAL chain retention have been exercised. Do not automatically prune WAL. The disposable CI exercise uses actual archive_command failures and recovery plus independent-key decryption, without a real offsite service; the existing named-target PITR drill remains separate.

Relay retry state rejects Boolean or out-of-range numeric fields. If a persisted retry deadline becomes more than five minutes in the future after wall-clock rollback, it is replaced by a bounded five-minute defer instead of stalling indefinitely. The relay rechecks the current outbox head before each attempt; an already acknowledged event is skipped on the next iteration. A concurrent manual acknowledgement during a network request remains an at-least-once ambiguity, so the receiver must deduplicate by event ID. Set the same approved `--max-unacknowledged-seconds` threshold on monitor and relay; it defaults to 900 seconds.

### Custodian-only retention and key rotation

The new `python3 -m scripts.archive_lifecycle prune-redundant LOCAL_COPY RETAINED_COPY --expected-sha256 DIGEST --minimum-receipt-age-days APPROVED_DAYS` defaults to dry run. Only an explicitly named, already manifested redundant ciphertext copy can be removed, and only when the same independently mounted retained copy verifies against the recorded digest. Apply requires both `--apply --confirm-approved-retention`. The age is receipt age, not capture age; the approved retention policy and dependency catalog still determine whether the copy may be retired. The command obtains nonblocking lifecycle locks in both stores in a deterministic order, refusing competing prune requests rather than risking deletion of both copies. Both private directories must support a writable lock file and reliable cross-process file locking. Quiesce other transfer/retention processes that do not use these locks and retain the independent storage authorization until the command finishes. Interrupted cleanup can resume using the surviving local manifest. This is not remote immutability enforcement or automatic deletion of WAL chains; never use it to retire the only recovery set.

On an isolated recovery custodian host, `python3 -m scripts.archive_lifecycle rotate SOURCE DESTINATION UNIQUE_ROTATION_NAME --expected-sha256 DIGEST --old-keyring PRIVATE_OLD --new-public-keyring PRIVATE_PUBLIC --new-recipient VERIFIED_FINGERPRINT --confirm-approved-rotation` streams GPG decryption into encryption with no plaintext file. The original ciphertext and its receipt remain intact; a new immutable directory records the old and new ciphertext digests and recipient. A failed or conflicting rotation must not overwrite the existing recovery set. Independently decrypt and restore the new archive, catalog the new key and distribute its verified copy before retiring an old key. Old WAL entries retain their original recipient, so old keys remain required until all dependent WAL and base sets are retired under approved policy. The synthetic test uses independent generated keys and checks that the old key cannot decrypt the newly rotated archive.

### Verified physical recovery sets

The recovery-chain tool joins a verified `pg_basebackup` manifest to a named recovery target on the same timeline. Seal only after verifying the physical backup with `pg_verifybackup`, recording the source cluster system identifier, target LSN/name, segment size and independently verified base recipient. The tool derives every required segment from the backup's WAL range through the selected target and verifies ciphertext receipts and full segment sizes. `python3 -m scripts.recovery_chain seal PRIVATE_SET BACKUP_MANIFEST --cluster ID --target NAME --target-lsn LSN --segment-size BYTES --base-recipient FINGERPRINT` expects `base.gpg`, its custody manifest and a private `wal/` directory containing the encrypted WAL entries. Store the returned catalog SHA-256 outside both stores with the recovery custodian. `replicate PRIVATE_SET APPROVED_MOUNT/UNIQUE_SET --expected-sha256 DIGEST --confirm-approved-target` verifies the complete set before atomic publication; `verify SET --expected-sha256 DIGEST` checks all expected bytes. The `restore-wal SET NEW_PRIVATE_DIR --expected-sha256 DIGEST` command checks the full set before decrypting WAL into a new isolated directory. Verify the extracted base's manifest SHA-256 and `pg_verifybackup`, recover to the recorded target, verify cluster identity and application evidence, revoke restored authentication and reconcile external side effects before reconnecting workflows. An unsigned catalog is not its own trust anchor. Verify the actual recovery key availability separately; the catalog lists required recipients without retiring any. No automatic chain pruning or timeline switching is supported. Bound the set to 1,024 segments and schedule full ciphertext verification outside latency-sensitive workers.

The disposable PITR drill now uses continuous encrypted archive_command output, a separately encrypted base, catalog verification, ciphertext-only replication, archive restart, missing/corrupt WAL preflight, independent recovery keys and deletion of the disposable source volumes before restoration. It records recovery duration and selected target age at source stop, which is intentional rollback age, not measured production data loss. Existing logical PostgreSQL and n8n recovery drills remain separate. The candidate still needs independent infrastructure, multi-timeline/branch recovery procedures, catalog provenance, approved chain retention and production recovery exercises.

### Independent recovery health and escalation

Run `python3 -m scripts.recovery_health PRIMARY_SET SECONDARY_SET --expected-sha256 INDEPENDENT_CATALOG_DIGEST --rehearsal-file PRIVATE_REHEARSAL --status-file PRIVATE_HEALTH/health.json --max-rehearsal-age-seconds APPROVED_AGE` from a separate trusted scheduler, not a request or worker. The rehearsal receipt is custodian-attested JSON with version 1, catalog_sha256, completed_at_epoch, status (passed/failed), and duration_seconds, recorded from an actual isolated restore; it is not a cryptographic proof and must be controlled independently. The check requires two different mounted filesystems, verifies the complete set on both, and publishes only aggregate integrity/redundancy/rehearsal status. Use a dedicated owner-only health directory. Configure `scripts.check_operations --recovery-health-file PRIVATE_HEALTH/health.json --max-recovery-health-age-seconds APPROVED_AGE --require-wal-archive --max-wal-archive-age-seconds APPROVED_WAL_AGE` with the existing outbox and relay. Missing, stale or invalid receipts, failed verification, lost redundancy and failed or stale rehearsal produce actionable alert codes; PostgreSQL archive disabled/failure/staleness also emits alerts. Archive staleness can be benign on idle databases; investigate workload and archive_timeout instead of assuming data loss. These are host-only checks and do not grant additional PostgreSQL privileges or expose filesystem details in operator HTTP responses. The approved external relay sends static alert metadata only. No generic pruning of `base.gpg` or a directory containing a recovery catalog is permitted; do not retire keys or whole chains until independently reviewed complete-set retention is approved.

When an optional WAL or recovery probe is disabled, unavailable or stale, the monitor retains previously opened conditions as unconfirmed rather than emitting false resolution events. A fresh observed result is required to resolve them. Optional PostgreSQL archive status queries use a savepoint to avoid losing already collected business health on a probe failure. During prolonged relay outages, repeated reminders for an incident with a pending opening/reminder are coalesced; existing IDs, new openings and resolutions are never removed or reordered. The authenticated operations page distinguishes queue health from independently verified recovery and delivered notifications without exposing host paths or secret status files.

Archive and WAL receipt readers reject duplicate JSON fields and non-finite constants. WAL files and ciphertext reads have explicit size bounds. Custody copy, WAL archive and recovery-set replication recheck the destination directory identity before publication and acknowledgement, reducing the chance of acknowledging to a replaced or unmounted path. This is defense in depth, not a substitute for an independently verified mount, storage identity and filesystem semantics. The integrated drill additionally rejects public-key-only WAL materialization without leaving a restore directory and checks actual recovery-health receipts against the successful rehearsal and simulated loss of a redundant copy.

### Explicit descendant timeline recovery

Version 1 catalogs remain readable. To seal a version 2 catalog, provide an explicit numeric descendant timeline and a private directory of PostgreSQL-generated history files via `--target-timeline NUMBER --history-dir PRIVATE_HISTORY`. The base backup must have completed on an ancestor before the fork. The catalog derives all required parent/descendant segment names (including both timeline versions of a split segment) and intermediate history files, checks the history plaintext against immutable encrypted receipts, and records normalized ancestry. Restore validates decrypted history again before publication. Never select PostgreSQL's implicit 'latest' timeline: use the catalog target timeline and named restore point explicitly, verify cluster identity before reconnecting, and retain all ancestors and recovery keys. Multi-range base backups spanning a promotion remain unsupported and fail closed.

The isolated PITR job now also promotes the first recovery target, uses an independent public-only archiver on that branch, seals a descendant catalog using the original physical base and actual PostgreSQL history, rejects a conflicting history, deletes the promoted source volumes and restores the explicitly selected descendant. This is a synthetic same-host exercise; the new drill must pass before claiming verified fork recovery.

### Recovery dependency review and reversible quarantine

Maintain an independently controlled private inventory JSON with version 1 and sets (each with an explicit id, catalog_sha256 and absolute canonical copies array). `python3 -m scripts.recovery_retention plan PRIVATE_INVENTORY --candidate-key FINGERPRINT` verifies every registered set, counts independent devices and shared base/WAL dependencies, detects conflicting plaintext WAL identity within the same cluster, and reports how many registered sets still require the candidate key. It never authorizes key retirement or WAL deletion, even if the candidate is not referenced: an inventory is not proof of global completeness. Unregistered storage, branch provenance, old rotations and actual key usability must be reconciled by the custodian.

`python3 -m scripts.recovery_retention quarantine SOURCE_SET RETAINED_SET --expected-sha256 INDEPENDENT_CATALOG_DIGEST` is dry-run-first and requires a verified complete matching survivor on an independent filesystem. With approved `--apply --confirm-approved-retention`, it atomically renames the entire redundant set to a private sibling quarantine name; no bytes or shared WAL are deleted. Repeat safely after interruption; use `--rollback` with the same confirmation to reactivate the copy. Both parent directories are locked, so opposing cooperating operations cannot each remove the other's active copy. Quarantine is not approved permanent retention, and a quarantined copy still needs key custody. Do not use outside the independently authorized custodian procedure; external storage semantics and noncooperating operations require separate control.

The inventory plan obtains bounded, nonblocking locks across registered copy parents; quarantine and dependency review use the same lock ordering. A separate private `plan ... --status-file PRIVATE_HEALTH/retention.json` publishes aggregate inventory, redundancy and candidate-key-reference status. Configure the monitor with `--retention-health-file` (uses the recovery-health age threshold). Invalid/stale evidence does not resolve previous hazards. A key not referenced by the registered inventory is still not approved for retirement. Real fork CI checks shared dependencies and reversible quarantine using actual encrypted parent/descendant catalogs; unit tests exercise competing quarantine requests, conflicting WAL identities and failed streamed rotation preserving the original.

### Complete-set recovery-key rotation

`python3 -m scripts.recovery_rotation SOURCE_SET NEW_PRIVATE_SET --expected-sha256 INDEPENDENT_CATALOG_DIGEST --old-keyring PRIVATE_OLD --new-public-keyring PRIVATE_PUBLIC --new-recipient VERIFIED_FINGERPRINT --confirm-approved-rotation` streams every encrypted base, WAL segment and timeline history into a new immutable set. Both GPG processes must succeed; source and destination custody parents are locked, and the original catalog and plaintext WAL identities remain unchanged. The new catalog and rotation receipt bind the original digest, new digest and recipient. No plaintext archive is written and no original ciphertext or key is retired. Record the new digest independently, verify new-key decryption and perform a new isolated restore before considering adoption. Rollback means retaining or selecting the original verified set, not deleting it. The CI fork drill additionally rotates the actual parent/descendant chain, independently decrypts the new WAL, compares base plaintext and rejects the old key. A failed rotation never publishes a partial set; no production key retirement is authorized.

Use `python3 -m scripts.recovery_chain target-settings SET --expected-sha256 DIGEST` to generate exact verified LSN and numeric timeline recovery settings with exclusive replay and pause as the default. The sealed LSN must be the end-of-record boundary returned by pg_create_restore_point, not an arbitrary record start. PostgreSQL must be able to read the following WAL record to recognize the exclusive boundary; if insufficient WAL is available, fail closed and retain the original set. This avoids ambiguous duplicate restore-point names. Supply the trusted isolated restore command separately. At pause, verify actual replay LSN, cluster identity and application evidence before an authorized promotion. The disposable fork drill exercises that sequence; production promotion remains separately gated.

### Base backups created after promotion

New version 3 catalogs require a single-timeline base taken after the promotion boundary, an explicit selected timeline and complete encrypted ancestry history. They support recovery on the base's own promoted timeline or a later descendant, without requiring pre-base WAL data. Previously sealed version 1/2 catalogs remain readable. A backup manifest spanning a promotion is still rejected; restart base capture after promotion and retain the previous verified chain.

The disposable PITR drill now captures a verified new physical base after promotion, seals its own timeline and complete ancestry, and recovers from that independent ciphertext after promoted source loss. It also replicates the fully rotated descendant set, imports only the replacement synthetic secret key into a fresh keyring, removes original disposable database volumes/keys/copies, and recovers at the exact paused replay boundary before explicit synthetic promotion. The common restore verifier checks base manifest digest, pg_verifybackup, pre-start cluster system identifier, paused LSN, expected records and revoked sessions. Production original keys and copies must never be removed by this rehearsal.

The disposable Compose n8n recovery exercise now additionally rotates its encrypted stopped-volume archive into a separately held replacement ciphertext, imports only the replacement test key, verifies the original volume unchanged before synthetic loss, removes only its verified Compose-owned disposable n8n volume and original synthetic keys/copies, then verifies the replacement volume digest and SQLite integrity and resumes the actual scheduled workflows. The original configured n8n application encryption key must still be held by the independent configuration custodian; rotating the backup recipient does not rotate the n8n application encryption key. This is distinct from the PostgreSQL physical PITR exercise, not a production full-stack RPO claim.

An independent custodian can enable version 2 recovery health evidence with `--recovery-keyring PRIVATE_CUSTODIAN_KEYRING --key-check-budget-seconds 900`. The verifier checks the complete ciphertext catalog and actually decrypts every object to a discard sink within a shared GPG deadline; no plaintext file is created. A verified key check is not a replacement for the exact-target database rehearsal. Keep private keys on the independent custodian, never the API/n8n host; publish only the private aggregate health receipt. Failed decryption generates a critical durable alert; legacy or unavailable key observations preserve previously opened failures rather than falsely resolving them. Only a fresh successful check resolves the key-usability condition.

Recovery replication now locks both custody parents in the same nonblocking deterministic order as retention planning, quarantine and rotation, refusing nested destinations and concurrent lifecycle activity. The HTTPS relay has a 15-second total main-thread acknowledgement deadline in addition to socket timeouts; on timeout it retains the same durable head and retry record, rather than acknowledging a late response. It rejects duplicate Content-Length headers and refuses to replace an existing process alarm. Use a supported POSIX scheduler and an external whole-process supervisor timeout for uninterruptible operating-system calls. Deeply nested malformed JSON is normalized to a fail-closed validation error.

### Coordinated disposable full-stack host-loss rehearsal
The existing live Compose recovery exercise now queues acknowledged order/support work while n8n is stopped, captures a verified physical PostgreSQL base and continuous encrypted WAL with API stopped, seals an exact target after a synthetic marker and before a second marker, and encrypts the matching synthetic configuration. It rotates PostgreSQL, n8n and configuration ciphertext to the same replacement test key and replicates the replacements. After removing the labelled disposable original volumes and original synthetic keys/ciphertext, it restores the matching configuration, starts PostgreSQL on a network-none recovery instance, checks manifest/cluster/paused LSN/queued records, revokes restored sessions before reconnecting the API, and starts n8n only after pending work is verified. Actual scheduled order/support and exception recovery must pass. No live application configuration or external provider data is used. Production coordinated capture requires a separately approved ingress and worker quiescence procedure.

### Promotion-coordinated physical capture
PostgreSQL 16 documents that promotion during a standby pg_basebackup fails (https://www.postgresql.org/docs/16/app-pgbasebackup.html). Do not try to seal a spanning capture. The local `scripts.physical_capture` coordinator pins the expected cluster system identifier, checks primary timeline before/after capture, validates copied control identity, single-timeline manifest and pg_verifybackup, and publishes only a fresh verified base into a previously absent owner-only staging path. It uses a bounded retry and monotonic budget; standby or failed backup attempts never publish, and each normal failed attempt is discarded. Interrupted hidden staging directories are not usable backups; inspect and clean only under authorized maintenance. Run on an approved local socket with a trusted backup role and separate custody procedure; the plaintext output is private staging, not an encrypted archive. Preserve the last verified chain until the replacement is independently sealed and recovered. CI exercises a capture request spanning actual promotion (waiting rather than capturing on a standby), then successful stable-primary capture.

The coordinated rehearsal seals `scripts.stack_recovery` version 1 over the exact physical PostgreSQL catalog, target timeline/LSN, replacement recipient, n8n ciphertext receipt and configuration ciphertext receipt. Keep the returned digest outside both storage systems. `verify ROOT --expected-sha256 DIGEST` rejects incomplete or conflicting generations before any restore. Ciphertext binding is not proof of coordinated capture, actual recipient usability or independent custody; the matching-key rehearsal verifies decryption and application state. The full-stack CI exercise simulates a missing n8n component before source loss and verifies the entire generation again after original disposable sources and keys are removed.


### Isolated full-stack health and escalation
On the independently managed recovery custodian, record the successful disposable full-stack rehearsal with a **matching full-stack catalog SHA-256**, completion epoch and actual duration. Then run `python3 -m scripts.stack_health PRIMARY_STACK SECONDARY_STACK --expected-sha256 INDEPENDENT_STACK_DIGEST --rehearsal-file PRIVATE_REHEARSAL --status-file PRIVATE_RECEIPTS/stack.json --max-rehearsal-age-seconds 3600 --recovery-keyring PRIVATE_REPLACEMENT_KEYRING`. The default requires independently mounted copies, verifies every PostgreSQL/WAL/n8n/configuration ciphertext object and its immutable receipt, checks that the replacement key decrypts all components within one 900-second budget, and publishes only secret-free aggregate results. An unavailable key check is never treated as a successful check. Copies sharing a filesystem are accepted only under the disposable CI confirmation, which is not evidence of actual offsite survivability. The rehearsal record remains operator-supplied evidence and is not a self-authenticating restoration attestation.

On the authorized private polling scheduler, pass `--stack-health-file PRIVATE_RECEIPTS/stack.json` to `scripts.check_operations` along with the existing durable outbox and `--max-recovery-health-age-seconds`. Stale or unavailable observations preserve previously open stack failures; fresh integrity, redundancy, rehearsal and key failures emit distinct secret-safe alerts through the existing ordered receiver. Recovery health is observational, not automatic retention or key retirement authorization. Clock rollback or damaged prior health receipts cannot publish a newer misleading receipt. Preserve the last usable backup set and matching original and replacement keys pending independent approval.

### Accessible operation and recovery observation

Named scrollable tables are keyboard-focusable. Recovery category links expose their current state, approval shortcuts target focusable sections, mobile sign-in retains its primary heading, and sign-in errors receive focus. A pending form submission keeps the native decision button value and focus, reports a status message and rejects another submission while waiting. Guided-run automatic refresh is opt-in for each run; use the manual refresh link when reading or reviewing evidence. These changes are subject to the existing browser gates and separate manual screen-reader review.

The disposable full-stack restore exercise passes actual failed and recovered aggregate receipts through the operational alert transition code. A missing observation must preserve a known redundancy failure; only fresh verified evidence resolves it. This tests local alert state, not external notification delivery or independent production custody.

### Durable scheduled action attempts (mock-only)

The scheduled action worker commits an approval-bound `started` checkpoint, attempt number, stable idempotency key and audit event before invoking the local adapter. A 30-second grace window prevents competing workers from taking over the same attempt; this is a recovery grace period, not a provider timeout or changed queue objective. The invocation transaction reacquires the subject and source locks and validates the same attempt and reviewed facts. A lost process, uncommitted result, expired checkpoint or changed evidence cannot authorize a second invocation: an unresolved checkpoint is quarantined as ambiguous on a due poll. A new action requires the existing reconciliation and approval rules. Completed outcomes commit per item, not as a 20-action transaction. The disposable preview retains its atomic local mock callback. No live adapter is registered; real providers still require authorized sandbox evidence, provider-specific guarantees and independent review.

The isolated PostgreSQL verifier checks checkpoint visibility from an independent connection and concurrent invocation uniqueness. The full-stack recovery exercise now seeds a committed interrupted mock attempt, restores it before restarting n8n, then requires the resumed schedule to quarantine the attempt without a duplicate or a recorded success. The existing pending-human-approval, queue recovery and encryption checks still apply. These are repository tests, not provider-side exactly-once guarantees or production recovery measurements.

Worker authentication accepts exactly one secret header; repeated credential headers are rejected rather than interpreted ambiguously. `N8N_BASE_URL` must be a credential-free HTTP(S) origin (a trailing slash is normalized); paths, query strings, fragments, and invalid ports are rejected. Settings validation suppresses input values in ordinary validation error strings. The isolated preview explicitly disables dispatch. This is input validation, not authorization of an external host; retain private network isolation and separately approve any real integration destination.


Worker lock contention: the order, support and exception/action polls record a sanitized failed poll on a PostgreSQL lock timeout when the database still accepts writes. The original request fails with the existing generic database error; already committed work stays committed. The action scan reapplies its transaction-local lock bound after committing delayed-order discovery. A later successful scheduled poll can restore worker health. Database outages still require independent availability and freshness monitoring.

Physical recovery health publication uses the same ordered custodian directory locks as full-stack health. An older clock reading cannot replace a newer receipt; a malformed existing receipt must be investigated before replacement. The health publisher must be able to access the private parent directories of both copies. Receipt freshness does not prove independent custody or a successful restore.

Automatic retry ceilings apply to already persisted failed deliveries and retryable actions when configuration changes. A due record that has reached the new ceiling is moved to exhausted, with an audit event and no additional business attempt. Pending queue monitoring includes these due records until that transition. An explicit existing operator requeue still permits a single new attempt, subject to the existing evidence and authorization checks. Interrupted started attempts continue to require reconciliation instead of retry.

Reconciliation retries are deduplicated against the entire saved assertion history under the subject lifecycle lock. An identical current assertion remains idempotent; an identical older assertion returns a conflict without altering the latest conclusion. Browser submissions that would resolve a dispute must also include the current assertion revision, so an already-open stale form cannot clear the dispute. New contradictory evidence can still be recorded. A fresh supported conclusion and the existing explicit requeue and evidence checks remain necessary before a blocked replacement may execute. The original ambiguous execution and its audit history are preserved.

Managed-identity transactions use the existing three-second PostgreSQL transaction lock bound for login, session resolution, logout, account administration and expired authentication-artifact cleanup. Contention returns the existing sanitized retryable 503 before an unauthorized mutation or a failed-login charge; a failed logout does not claim that its session was revoked. After the blocker is released, the normal operation can be repeated. The disposable PostgreSQL identity verifier exercises these transitions. Operator error pages focus their primary heading; a reconciliation conflict provides a server-generated link to the current approval and its action region without trusting a client return URL.

The optional classifier now uses a credential-isolated HTTP request (no inherited proxy configuration or redirects) and accepts only a completed, exact structured response with a valid category, safe opener, integer confidence in range and database-safe missing-information text. Ambiguous JSON or malformed results use the existing local policy fallback rather than persisting provider-supplied draft content or consuming an additional business attempt. The preview refuses classification even if optional adapter settings are changed in memory. Tests use only synthetic HTTP fixtures; external AI remains subject to separate authorization and privacy review.

Physical PostgreSQL and full-stack catalog verification binds the exact bounded metadata bytes being parsed to the independently recorded SHA-256 digest. It also checks the catalog again after checking the component receipts. A transient replacement during parsing, even if restored before the final digest check, is rejected. Preserve existing ciphertext and catalog copies on failure; no deletion or key retirement follows from a verification failure. This is a metadata integrity improvement, not evidence of independent offsite custody.

The optional external classifier requires explicit ALLOW_EXTERNAL_AI=true as well as the existing mode and credential in every environment. Both support orchestration and the adapter itself enforce the boundary at invocation time, including after configuration changes in memory. Unauthorized configurations outside production fall back to local classification; the existing production startup rejection remains. Preview stays local even with synthetic opt-in settings. This change does not grant authorization to send any actual customer text.

Independent key checks and WAL restoration now verify the ciphertext length and digest on the same open file descriptor passed to GPG, then recheck its identity after decryption. Key checks include this streaming verification within the existing deadline and retain final whole-set verification. A transient ciphertext replacement after an earlier catalog check fails before decryption, even if the original is restored later. WAL failure leaves no published plaintext destination. Synthetic tests cover PostgreSQL, n8n/configuration custody and WAL replacement; real encryption remains covered by the existing disposable GPG and recovery rehearsals.

Browser inquiry validation now returns the same form with safe bounded input and the original request key intact, focuses a linked error summary and marks invalid fields. Conflicting request-key replay does not mint a replacement key or create a second case; the operator must explicitly open a blank inquiry for a separate request. Invalid or missing keys are not silently replaced. Machine clients keep their existing 422/409 responses. Managed Chromium exercises correction and keyboard navigation before the actual scheduled triage/reviewer journey.

The action recovery queue now uses the same recovery classification as the main workspace. Historical ambiguous/disputed executions remain visible after replacement, started checkpoints are shown as uncertain rather than merely queued, and blocked successors can be filtered without suggesting they can run. Delivery/support manual requeues with retained backoff remain visible under both recovery and scheduled filters. Queue navigation retains these categories. These are operator workflow corrections; they do not change execution eligibility, retry deadlines or reconciliation authority.

A stale browser decision that disagrees with the persisted decision now returns a focused conflict notice on the current approval record, preserving queue context. Identical decision replays retain the existing idempotent redirect and machine clients retain the existing response contract. Stale evidence also focuses an explicit decision-not-saved notice. The managed Chromium exercise opens two tabs, saves rejection in one, submits stale approval in the other and verifies keyboard navigation to the recorded decision. No second decision or action is recorded.

A nonempty Shopify event ID is checked against the first accepted minimized payload for its shop and topic, even when a replay uses another delivery ID. PostgreSQL serializes competing claims for that scoped event and migration 0010 indexes the lookup without deleting or rewriting historical receipts. Identical input under a new delivery ID retains the existing durable receipt and stale-order behavior. Changed input returns 409 and a privacy-minimized conflict audit; distinct topics remain separate. This is a synthetic application replay contract, not proof of Shopify's external delivery semantics. The HMAC authenticates the body, not the headers; approved TLS ingress and development-store validation remain required.

Support draft refresh now revalidates the persisted order link against the original reference, customer email, and selected shop using the same unique-match rule as intake. A changed or ambiguous match blocks the old approval; refresh explicitly removes the invalid link and records a privacy-minimized audit event before creating a new pending review without the unverified order facts. It never silently substitutes another order. Historical approval snapshots remain unchanged. The synthetic signed-update test covers approval, changed customer identity, blocked scheduled execution, redacted fresh review and one mock outcome.

Managed account browser forms include the last persisted account-administration audit version. The target account and version are checked under the existing account-management transaction lock before a mutation. A stale form returns the current paginated account list with a focused conflict notice instead of applying the stale change. No new schema or session token is required; existing nonbrowser administration callers retain their contract. The managed browser verifier exercises revocation followed by a conflicting stale-tab role change.

Startup migrations share the API configuration preflight and fail before DDL if the deployment configuration is invalid. The API process is started with exec after successful migration. Managed HTTPS operator origins reject control characters, backslashes and zero ports rather than silently normalizing ambiguous input. Optional integration credentials must be isolated from each other and required application/worker/encryption secrets in production. No external integration is enabled by these validation changes.

### Opt-in split-role private staging configuration

`deploy/restricted-runtime.compose.yml` is a third Compose overlay, applied after `docker-compose.yml` and `deploy/staging.compose.yml`, and requires Compose 2.24.4 or later. It replaces the API's inherited environment file and explicitly overrides the migration-owner URL, while preserving the private staging network, gateway, cookie, confinement and mock-only controls. Set `POPIFY_RUNTIME_ENV_FILE` to an independently protected runtime-only environment file outside the repository and build context. It must contain the separately managed application, worker and n8n encryption settings and the approved runtime configuration. Supply `POPIFY_RUNTIME_DATABASE_URL` to Compose through the approved secret-loading mechanism; the overlay requires this value explicitly because an environment-file entry cannot override the base service's environment mapping. Never copy the original owner `.env` into this file or include migration-owner credentials. Do not print the fully resolved Compose configuration because it contains secrets. Provision the login, perform migrations and verify its grants separately before starting the restricted API; the overlay never grants roles or runs migrations. The existing owner-capable development/staging configuration is unchanged for compatibility, but is not an acceptable split-role deployment. Use the overlay only on an explicitly approved private host after review and recovery rehearsal.

The disposable private staging job creates an isolated synthetic login in its existing test database, checks the resolved service configuration without logging credentials, replaces only the API with the restricted overlay, and verifies the running identity, absence of owner credentials, DDL denial, preservation of existing records, HTTPS login and private route isolation. It does not provision real logins, exercise real merchant data, or authorize staging.

### Independent scheduler watchdog

Opt in to `--record-heartbeat` on the existing scheduled `scripts.check_operations --outbox-file` and `scripts.relay_alerts --outbox-file` commands. Each publishes a separate owner-only completion receipt inside its serialized scheduler boundary; an idle, successful relay records completion too. An independent scheduler runs `python -m scripts.watch_operations --outbox-file /private/monitor/outbox.json --max-monitor-age-seconds 180 --max-relay-age-seconds 180 --max-pending-age-seconds 900` (illustrative values, agree actual cadence and tolerance with the owner). It does not query the database, send messages, change outbox state, or acknowledge events. Missing, corrupt, future or stale receipts, a recorded exit 2, unavailable outbox and overdue events return 2; fresh attention returns 1; fresh healthy schedules and clear outbox return 0. A manual acknowledgement or listing cannot refresh monitor liveness. Route failures through an independent escalation channel so the failed relay cannot suppress its own alarm. State-file mode is unchanged. Receipt freshness is evidence of completed local commands, not external alert delivery, host availability or independently authenticated monitoring. The scheduler and independent alert route still require approval.

### Recovery objective evidence

The full-stack synthetic recovery exercise now prints a separate `SYNTHETIC RECOVERY OBJECTIVES` aggregate after the exact PostgreSQL restore point, original marker exclusion, restored identities and real scheduled processing have been verified. It measures the verified PostgreSQL point's age at synthetic source loss and the interval from that loss to verified service; it preserves the original 24-hour RPO and 4-hour RTO limits. The offline evaluator rejects contradictory chronology and never approves a gate. The measured point is not a complete operational RPO for all components; the independent custodian and operator must verify actual data coverage, coordinated n8n/configuration recovery points, clocks, host-loss timing and complete service restoration on the approved target.

### Keyed audit integrity checkpoints

On a separately approved custodian host with a read-only PostgreSQL connection, use `python -m scripts.audit_checkpoint --key-file /private/key --output /private/checkpoints/new.json --confirm-approved-checkpoint`. The independently generated 32-byte binary key must be unique to the environment and must not enter application containers, Git, logs or CI artifacts. For every later checkpoint require the independently held prior file using `--previous`; without `--output` the command only verifies. It reads one repeatable-read PostgreSQL snapshot, with statement/lock and overall time bounds, up to 50,000 audit rows and 1 MiB per serialized row. It fails closed on missing or altered previous rows, and permits later-committed lower sequence IDs. A new checkpoint is private, authenticated and no-clobber; output reports counts only. It cannot verify completeness before the first checkpoint, prevent an owner or key custodian from forging evidence, or establish immutable storage. The canonical representation is PostgreSQL JSONB under UTC; independently review server/version changes before comparing. Keep the checkpoint and key under separately approved custody, compare against the independently retained latest generation, and never discard prior checkpoints to clear a failure. Do not enable this workflow against actual records until privacy, access, retention, size, scheduling and custody are approved. No upload or deletion is implemented.

### Audit comparison monitoring

An independently approved custodian can run the audit checkpoint command in comparison-only mode with `--previous`, `--key-file`, `--status-file` and `--confirm-approved-checkpoint`. This mode refuses new checkpoint output and publishes only the aggregate status and comparison start time, under an owner-only custody lock. Use a dedicated receipt path separate from the key and prior checkpoint. Schedule `check_operations` with `--audit-health-file` and an approved `--max-audit-health-age-seconds` to observe the receipt. A missing, stale, corrupt or unavailable observation opens an audit health alert without clearing a known integrity failure; only a verified comparison can clear that failure. The relay projects the two new codes through its existing minimized external schema. No raw audit data, key, checkpoint digest or row counts are included in the receipt. The trusted receipt channel, exact independently held previous generation, key custody, schedule and notification receiver still require approval; the receipt is not signed off-host evidence.

### Required recovery evidence checks

The independently approved custodian may supply a private recovery point witness to `stack_health --point-witness-file`. The strict JSON fields are `version: 1`, `catalog_sha256` (independently recorded exact stack catalog digest), `scope: "operator_supplied"`, and `verified_point_epoch` (UTC integer seconds for the last independently verified PostgreSQL point). The witness must be confirmed against actual source and restore evidence by the custodian; do not use file modification time, a scheduled backup time, or a fabricated timestamp. The receipt exposes only scope and point age, not the digest. Future, malformed, mismatched or unavailable evidence is refused. Synthetic witnesses are accepted only in the explicitly disposable recovery CLI; they do not satisfy an ordinary monitor's required witness.

Use `check_operations --require-recovery-key-check` with the PostgreSQL recovery receipt, and `--require-stack-key-check --require-stack-point-witness` with the full-stack receipt, once the custodian schedule and evidence channel are approved. Missing key verification or witness now raises a distinct critical alert; an unknown observation cannot resolve a prior integrity or point-age incident. The monitor ages the recorded point further as the receipt ages and opens an alert above the existing 24-hour RPO objective. Older receipt versions remain readable, but cannot satisfy these opt-in requirements. This is an observation of PostgreSQL point age, not proof of complete operational RPO, data coverage, or coordinated n8n/configuration freshness. Verify the separate complete recovery and RTO evidence before release.

### Restricted staging configuration and grant drift

The private Compose staging overlay enables `PRIVATE_MOCK_STAGING=true`. Application and migration startup refuse external AI, provider or Shopify intake credentials, synthetic action-failure injection, missing HTTPS origin or trusted proxy scope, an unexpected worker origin, and non-managed/non-PostgreSQL configuration in that profile. The only configured worker origin permitted there is the internal Compose n8n origin (or no origin with dispatch disabled). The base development and separately authorized integration profiles are unchanged. The restricted runtime readiness probe now rechecks the authenticated database grant contract using its read-only transaction, after ordinary schema and administrator checks. It fails with generic 503 on drift; liveness still distinguishes a running process from readiness. This does not automatically stop already running workers or revoke grants. The disposable PostgreSQL verifier demonstrates actual drift detection and recovery after a synthetic owner change. With the approved runtime-only connection, use `check_operations --require-runtime-grants` to independently observe the contract and open a minimized critical alert. Disabling the check cannot resolve a previous failure. Do not enable the check with the migration-owner connection. Review probe latency and database/network conditions before choosing the approved monitoring cadence.

### Measured full-stack rehearsal acceptance

For separately approved custodian rehearsals use `stack_health --require-measured-rehearsal` with a private version 2 rehearsal record: catalog_sha256 (exact independently recorded generation), scope (operator_supplied), last_verified_epoch, loss_epoch, restored_epoch (UTC integer seconds), and status (passed/failed). Record restored_epoch only after the full approved service-verification sequence completes; keep actual custody, point coverage and service evidence separately. The existing 24-hour point-age and 4-hour loss-to-verified-service limits are applied independently. A claimed pass outside either limit becomes failed; mismatched, stale, future, contradictory, or synthetic-only evidence in an ordinary check is unavailable. With `check_operations --require-measured-stack-rehearsal --stack-health-file ...`, legacy or synthetic receipts cannot resolve the required rehearsal failure. The existing disposable CI uses its exact observed chronology and explicitly allows synthetic scope; it does not establish deployed RPO/RTO. Existing legacy receipt readers remain compatible when the new requirement is not selected. No automated restoration or promotion of a deployed database is authorized by this procedure.

### Private watchdog observation history

The independent watchdog optionally records one aggregate status per observed invocation using `--history-file`, `--history-scope operator_supplied`, `--history-start-epoch`, `--history-end-epoch` and `--history-interval-seconds`. Select an approved finite UTC window with an integral number of slots (60–86400 second cadence, at most 10,000 slots); use a separate owner-only file per window. The record contains only the supplied scope, window and timestamp/status pairs. It preserves earlier observations on replay, conflict, clock rollback, corrupt history or capacity exhaustion; it never rolls over or deletes evidence automatically. A failed history publication makes the watchdog return 2. Run `python -m scripts.watchdog_history HISTORY_FILE` to summarize elapsed slots, worst observed status per completed slot, unobserved completed slots and open-slot observations. A healthy observation never erases a failure in the same slot. An unobserved slot is not evidence of health, and observations are not continuous service uptime or proof of external alert delivery. Schedule and archive the private history under the approved owner's retention/custody procedures; do not treat synthetic history or a supplied scope as operational approval.

The PostgreSQL-only recovery health command also supports `--require-measured-rehearsal` with the same version 2 exact-catalog chronology and original limits used by full-stack health. Select `check_operations --require-measured-recovery-rehearsal --recovery-health-file ...` to require operator-supplied measured rehearsal scope instead of a legacy or synthetic pass. The disposable PostgreSQL PITR and replacement-only key exercises now record the actual observed restore completion, synthetic source-loss origin and selected point rather than a placeholder zero-duration pass. Their results remain synthetic database recovery, not full service or deployed RPO/RTO evidence. No replication or retention behavior is changed.

### Distinguish scheduler completion from verified delivery

The optional `relay_alerts --record-delivery-evidence` writes a private sibling of the outbox only after a real local or HTTPS receipt sink verifies delivery and before acknowledging the durable event. A failed write preserves the event for idempotent replay. Receipt framing requires the full declared body; a truncated response is a temporary failure. The receipt records only delivery kind and verification time, not recipient URL, token, event ID or content. Idle relay invocations and manual acknowledgements do not refresh it. Use `watch_operations --required-delivery-kind https --max-delivery-age-seconds <approved age>` to surface missing/stale observations via the independent escalation path. Choose the interval with the owner: quiet periods can legitimately have no delivery, so absence is unobserved, not proof of outage. Local receipts cannot satisfy HTTPS evidence. The observation does not identify the destination, prove current reachability, or prove independent custody/staffed response. Preserve prior files and use a separate approved outbox when changing receiver identity; do not treat historic or loopback receipt evidence as external acceptance. No automatic test notifications are sent.

### Independently selected audit baseline

For approved audit verification, keep the selected checkpoint's authenticated manifest value in a separate private custody record. Supply that exact 64-character lowercase hexadecimal authentication value (optionally one newline) as `audit_checkpoint --anchor-file` together with `--previous`. The checkpoint must authenticate with its independent key and match the supplied anchor before comparison; an older otherwise-valid checkpoint cannot silently substitute for the selected baseline. The existing output remains no-clobber. The aggregate receipt records only whether the supplied baseline matched, never the anchor or key. `check_operations --require-anchored-audit-checkpoint --audit-health-file ...` treats legacy verified receipts and anchor mismatches as unavailable, preserving an earlier integrity failure. The operator must confirm the provenance of the anchor and preserve previous checkpoints independently; the application does not select the authoritative baseline, rotate the anchor, or establish immutable off-host custody. The existing bounded checkpoint capacity remains a limitation to review before sustained use.

### Queue timing integrity and worker diagnostic minimization

The queue histogram excludes negative or nonfinite first-attempt latency observations instead of silently recording them as instant successes. A fixed-kind invalid-sample counter and private Prometheus alert make this evidence gap visible without interrupting the committed workflow or imposing a new performance target. Review clock accuracy and measurement coverage before interpreting latency. The queue p95 alert now compares the fraction meeting the exact 120-second cumulative bucket, grouped by queue and limited to the approved scrape job, retaining the original ten-minute observation and alert hold. No observations do not demonstrate compliance. Process uptime uses a monotonic clock, not wall-clock subtraction. Worker delivery failure and optional classifier fallback logs retain bounded event/error-type diagnostics without caller-supplied webhook or request-key identifiers; the original durable correlation and business evidence remain in the protected database. Use Recovery and approved audit access to investigate the affected records.

### Recovery output separation

PostgreSQL and full-stack health publication require the mutable status destination to be outside both protected recovery-generation directories and any supplied keyring. It must not alias the source rehearsal, supplied point witness or reserved lifecycle lock. The check happens before verification or publication, including resolved path aliases, and preserves original evidence on a configuration mistake. Put health receipts in their own private directory; this validation does not change any transfer, replication, retention, deletion or restore operation.

### Bind delivery observations to an approved HTTPS endpoint

When the designated alert owner has approved the receiver configuration, provision a separate private 32-byte random binding key, distinct from receiver credentials. Use `relay_alerts --record-delivery-evidence --delivery-binding-key-file ...` with the existing explicitly approved HTTPS sink. The verified receipt records a private keyed binding of the actual normalized host, port and path, never the URL or token. In the independent watchdog configure `--required-delivery-kind https --max-delivery-age-seconds ... --expected-delivery-url-file ... --delivery-binding-key-file ...`; the expected URL is independently supplied in an owner-only file (ASCII HTTPS URL with optional final newline). The watchdog does not contact the receiver. A legacy unbound receipt, different endpoint or key, invalid private input, or stale observation cannot satisfy the required evidence. Aggregate output contains no binding, key or destination. This is optional configuration protection, not proof of endpoint ownership, current reachability, approved TLS custody, durable external response or staffing. Continue using separate outboxes for receiver changes and preserve prior evidence; no automatic probe alerts are introduced.

For local pilot-value, workload-histogram and operating-cost assessment inputs, use bounded regular files, with operator-supplied evidence in a private owner-only directory and file. The readers reject special files, final-file symlinks, changing input, and multiply linked or shared operator evidence. Never put private input files in Git or CI artifacts. Required comparable-mix reports return a nonzero result when the supplied mix is not matched.

### Correct an incomplete reconciliation without losing evidence

HTML reconciliation field validation now returns the approval detail with a focused error summary, links to invalid fields, and bounded valid input preserved. The submitted observed revision must still match the current assertion before correction values are redisplayed. If state changed, the form is cleared and the operator must review the current saved history. Invalid submissions do not append evidence, run an action or change approval state. Existing history replay and conflicting-assertion checks remain authoritative; lifecycle conflicts still require reviewing the current record. No customer or provider action is enabled.

### Observe admission rejections without collecting input

The API exposes fixed-kind/reason aggregate admission rejection counters, including login/mutation capacity, invalid length, size and timeout. The private capacity warning surfaces rejected requests independently from successful acknowledgment latency. This is a diagnostic alert using the existing admission limits, not a new release threshold. HTML operator form rejections before parsing return a focused error page without session or form content; integration responses preserve JSON and retry headers. Routing errors also use the operator error template for HTML. Queue/recovery search rejects database-unsafe text before querying and drops invalid search context from record links. Review pressure and existing request limits rather than bypassing admission protection or blindly replaying actions.

### Invalid pending timestamps

Queue health counts missing or future intake/decision timestamps separately from legitimate future retry deadlines. Valid oldest-wait observations exclude invalid records; the operator table, durable monitor and private Prometheus gauge expose the invalid count. An invalid eligible record does not prove that a previously open overdue incident has resolved. Inspect application/database clocks and saved evidence before interpreting latency; do not rewrite business or audit history to clear an alert. This diagnostic does not change scheduling, execution authorization or any workload acceptance threshold.

Accessibility regression coverage includes all detected WCAG-tagged axe violations, saved record and request rejection pages, and a text-spacing layout exercise without weakening the production CSP. Keep control boundaries visible and allow controls and headings to wrap rather than hiding overflow. Treat new automated findings as defects, not as evidence to waive the original accessibility gate.

### Stable private monitor and relay inputs

Mutable monitor state, retry/heartbeat records, lock files and receiver credentials require owner-only regular files with a single link. Bounded binary reads verify size and descriptor identity/change metadata before and after reading; corruption or concurrent change fails closed without acknowledging or replacing saved events. Lock acquisition verifies that the named file is still the acquired inode. Local immutable receipt replay deliberately permits a leftover temporary hardlink from interrupted no-clobber publication, but requires stable identical bytes. Keep monitor directories on trusted private storage; these safeguards do not establish independent external immutability or delivery. Do not remove saved alert events to recover from an invalid file; resolve custody with the operator and preserve the original record.

The disposable worker/API interruption check also queues six signed order identities and twelve independent support cases through concurrent HTTP replay pairs while n8n is stopped. It verifies that durable receipts survive the API restart without processing, then that actual scheduled workers drain the mixed fixture with unique processing/draft evidence and no unapproved execution. New signed acknowledgments retain the 500 ms p95 objective; outage-inclusive receipt-to-processing/draft times are reported separately and must not be interpreted as the normal 120-second queue objective. No production traffic, scheduler change or provider call is exercised.

Approval and isolated-preview history uses exact persisted subject relationships in addition to correlation values. A shared caller-provided request or delivery key cannot attribute an unrelated audit row to an approval. Current linked-order audit context on the approval page is shown only when the existing order identity still verifies; the approval's own historical evidence remains visible. No stored audit event is changed or deleted.

### Review and notification incident integrity

Pending human review age excludes missing or future creation timestamps while preserving the total pending count. The operator page, private metrics and durable alert relay expose the invalid count or corresponding warning; the monitor retains an existing overdue-review incident until the timing evidence can establish recovery. The overdue Prometheus gauge uses the same configured human review threshold, not the normal processing queue objective. Investigate invalid records without editing history or authorizing work automatically.

The independent watchdog reads the durable retry record as well as completed scheduler heartbeats. A temporary or blocked delivery for the current pending head, or unreadable retry metadata, reports unavailable even if the last relay heartbeat is fresh. An interrupted in-flight attempt remains pending; the existing retry schedule reuses the immutable event ID. Old retry metadata cannot mark a different head as blocked. Inspect the private receiver and retry state and escalate independently; never delete an alert or fabricate a receipt to restore health. These are local sampled observations, not proof of external receiver uptime or staffed escalation.

New retry records bind the pending event ID to the digest of its complete saved content. The independent watchdog rejects a mismatch and the relay refuses to resend changed content. Existing valid version 1 retry records remain readable and are upgraded on the next delivery attempt; they cannot establish historical content integrity. Both relay paths compare the actual accepted event under the outbox lock before acknowledgement, retaining contradictory records for investigation. The explicit manual receipt acknowledgement contract remains unchanged. Do not edit saved events or retry digests to resume delivery.

A failed WAL archive and a stale or missing last-success observation are independent incidents. Archive failure must not resolve an existing stale-custody alert; disabling archive observation preserves both previously open conditions until fresh evidence becomes available. The existing isolated PostgreSQL archive failure/recovery exercise runs the same read-only query and classification used by the monitor. It verifies simultaneous failure and staleness while custody is missing and fresh success after recovery, without changing operational archive settings.

### Reconciliation assertion consistency

A confirmed non-execution assertion releases a related action only when the original approval is approved, its execution remains ambiguous, its current conclusion matches the approval, the append-only revision chain belongs to that execution and approval, and each assertion has exactly one matching audit event. A missing, contradictory or detached assertion cannot authorize a replacement or retry. The Recovery workspace and record guidance use the same consistency check; isolated preview provenance excludes inconsistent assertions. Inspect preserved records and independent audit checkpoints, and escalate contradictory data to the maintainer; do not rewrite history or manufacture a confirmation. These checks protect mock execution and do not establish provider truth or independent audit acceptance.

Inconsistent terminal reconciliation claims now generate a separate critical, content-free operational alert and private recovery-attention metric. The record page labels invalid assertions as inconsistent rather than confirmed. New assertions cannot repair missing or contradictory history by appending more rows; the existing legitimate dispute-resolution process is unchanged. The disposable PostgreSQL corruption exercise verifies the runtime guard, operator recovery classification, alert and restoration after rollback alongside the synthetic cohort check.

### Shared custody and mutable health status integrity

Recovery, rotation, retention planning, audit comparison and private pilot capture use the common nonblocking custody lock. The lock must be a private regular file with exactly one filesystem link; verify the directory and named lock identity before entering the operation, and report detected replacement on normal completion. These checks detect invalid or replaced cooperating locks; they do not make an owner-controlled filesystem immutable against a malicious local administrator. Keep the approved directories dedicated to the custodian and quiesce noncooperating processes.

Mutable PostgreSQL, full-stack, audit and retention health receipts now reject additional filesystem links during read and publication. Unknown custody preserves existing incidents instead of accepting an aliased healthy receipt as recovery. Remove unexpected aliases only after independent investigation and authorized custody correction; rerun the approved check. Retention health publication also refuses clock rollback, matching the other health publishers. Immutable archive publication and independently held digest checks retain their established behavior. The disposable PITR verification now exercises a multiply linked health receipt after actual restore and confirms the unchanged receipt remains readable only after custody is corrected.

### Bind recovery health to the selected generation

A fresh health timestamp alone cannot prove that the selected backup generation was checked. After independent custody approval, use a dedicated 32-byte generation-binding key on the custodian only. The optional bound mode requires measured rehearsal mode. Create a new private expected-generation file with the recovery_binding command using --kind postgres or stack, --expected-sha256, --key-file, --output and --confirm-approved-generation. Verify the chosen catalog through the existing independent custody procedure; transport only the opaque expectation over an approved authenticated path, not the binding key, catalog or recovery keys. Do not reuse a binding key for another purpose.

Pass --generation-binding-key-file to the appropriate recovery_health or stack_health publisher and --require-measured-rehearsal. Configure check_operations with --recovery-generation-binding-file or --stack-generation-binding-file alongside the corresponding health receipt and all already required key, rehearsal and point-witness checks. Version 4 receipts carry a purpose-separated keyed binding to the actual supplied catalog digest. They require the matching expectation; legacy, mismatched, invalid or unconfigured bound receipts are unavailable rather than healthy. The status CLI and monitor do not expose the binding. Changing the selected catalog requires a new independently selected expected file, then a fresh matching check. A binding is not an authentication mechanism for the entire health receipt or proof of independent custody, approved recovery, actual operational RPO/RTO or deployment authorization. Preserve existing receipt protection, trusted scheduling and independently reviewed evidence.


### Independent rehearsal expiry and receiver selection

Measured PostgreSQL and full-stack publishers now emit version 5 receipts
(version 6 when generation-bound). Their rehearsal validity deadline is
derived from the actual validated completion epoch and the configured
maximum rehearsal age, not from the time the health receipt is republished.
The monitor checks that deadline on each read, even while the receipt itself
is fresh. Expired rehearsal evidence opens or retains the existing critical
rehearsal alert while independent integrity, redundancy and key observations
remain visible. Strict measured-rehearsal monitoring requires the deadline;
older version 3/4 receipts remain readable but cannot satisfy strict measured
mode. Republish from the genuine measured witness after upgrading both
publisher and monitor; do not edit the receipt or extend a deadline to clear
an incident. The existing 24-hour RPO and four-hour RTO checks are unchanged.
The private rehearsal and point-witness readers also reject multiply linked
or substituted files and private directory aliases.

A receiver-bound HTTPS delivery receipt requires the matching independently
selected receiver even when inspecting without the binding options. Missing
receiver configuration cannot downgrade a bound receipt to generic observed
HTTPS delivery. Continue to require actual approved receiver verification
and separate scheduler escalation; no live receiver or custody configuration
is modified by this repository change.


### Bounded trailing wake-up hint

An enqueue received during an active optional n8n wake-up now coalesces into
at most one trailing notice for that queue after the existing minimum
interval. This avoids losing the hint when the first worker has already
selected its batch. A continuous burst cannot keep extending a response's
background task: additional work during the follow-up relies on the durable
scheduled polls. The two-second HTTP deadline, minimum notice interval,
per-process queue serialization, mock-only extra support dispatch and
existing polling/batch limits remain unchanged. This is a best-effort
latency improvement, not a durable dispatch guarantee; durable intake,
worker idempotency and scheduled recovery remain authoritative.


### Worker incident continuity and mutable health custody

A stale, future-dated or disabled worker observation cannot resolve an
existing worker failure incident. The monitor retains the earlier incident
as unconfirmed while separately opening the stale-worker alert if the
worker is enabled. A fresh healthy poll is required to resolve the failure;
a fresh failed poll confirms only that polling has resumed. Keep the
existing 180-second worker staleness and 120-second queue age thresholds.
The operational status view remains a snapshot, not the durable incident
history; inspect the independently maintained outbox for unconfirmed codes.

Mutable recovery, stack, audit and retention receipts now use the same
stable private descriptor reader as selected generation evidence. A
substitution during parsing or an additional filesystem link cannot provide
a valid observation. Immutable catalog verification keeps its existing
digest and archive semantics. These checks do not replace independent
custody and authenticated evidence transport.


### Timing metric startup and integrity

The two known first-attempt queue histograms now expose their zero counters
and cumulative buckets before the first observation. A scraper can establish
a baseline before work arrives; the first slow sample no longer disappears
because the series was created with a nonzero counter. This cannot recover
samples recorded before the first scrape or during a monitoring outage.
Unknown queue labels and invalid timing samples are excluded and counted
through the existing fixed-label invalid queue counter. Invalid webhook
acknowledgment durations are excluded from timing histograms and reported
by a separate counter and alert; accepted HTTP requests still contribute to
request counts. The 120-second and 500-ms objectives remain unchanged.

Worker completion timestamps and attention metrics now derive from the same
latest-by-audit-ID snapshot, avoiding three extra independent database
queries and rejecting future-dated completion timestamps. A zero completion
timestamp means unavailable evidence, not a recent success. A separate
fixed-workflow metric and alert identifies future timestamps in the latest
poll, completion or failure observations. This complements durable incident
continuity; actual scraper, receiver and on-call verification remains
necessary before operational acceptance.


### Disposable image acquisition and worker admission under pressure

CommerceOps acquires the existing PostgreSQL, n8n and (where needed) nginx
images before starting the disposable stack. A bounded three-attempt pull
budget retries recognized transient registry transport errors, with a
90-second timeout per attempt and 5/15-second backoff. Distinct image pulls
run concurrently. Permanent authorization, tag and integrity failures are
not retried. An exhausted pull fails the job; no substitute image or skipped
assertion is allowed. Compose starts once using the acquired service images;
application build, readiness, worker execution and workload assertions
are not retried by this helper. BuildKit base image resolution and package
mirrors remain separate dependencies. This is CI resilience, not a registry
availability guarantee or a deployed recovery mechanism.

The application keeps the existing aggregate 64 concurrent mutation bound
and four-login bound. Four aggregate slots are reserved for authenticated
internal worker POST requests: ordinary mutation intake has a 60-slot
sub-budget. Duplicate, absent or invalid worker credentials do not qualify.
All requests still share the aggregate limit, and endpoint authentication,
body bounds, transaction limits, private ingress and durable polling remain
unchanged. Admission rejection continues to emit the existing fixed-label
capacity metric. This protects scheduled draining under concurrent intake;
the reservation size is a provisional per-process engineering choice,
not a deployed capacity claim. Verify the original workload profiles and
representative approved topology before release.


### Interrupted delivery versus active relay

The independent watchdog checks the existing relay lock without waiting when
the durable pending head has an in-flight retry marker. A held valid lock
means the relay can still be processing the receipt. An available lock means
the previous attempt was interrupted, and immediately reports unavailable
through the independent scheduler exit-2 escalation, even if the preceding
relay heartbeat is fresh. An invalid or missing lock fails closed. The
watchdog never acknowledges, rewrites or retries delivery; the existing
idempotent retry path retains the original event and backoff.

Monitor, outbox, heartbeat, retry, receipt and observation history readers
now validate file identity through parsing, using the same private bounded
reader as other mutable health evidence. Substitution or removal after the
initial lookup fails rather than initializing empty state. The lock
acquisition also rechecks the owner-only directory identity. This remains
local consistency protection in a trusted private directory; independently
owned scheduler escalation and actual external receipt recovery must still
be exercised before operational acceptance.


### Standalone archive rotation and retention custody

Standalone rotation now holds both source and destination lifecycle locks
in deterministic order, matching complete-set rotation and redundant-copy
cleanup. The source is verified while locked, and original bytes and both
directory identities are checked again before publishing a replacement.
Competing cooperative cleanup cannot remove the original during rotation.
Rotation receipts and mutable retention inventories require a stable,
owner-only single-link read with strict metadata validation.

Before applying explicitly approved redundant-copy cleanup, both directory
identities, the reserved recovery-set catalog boundary and the source
ciphertext/receipt identities are rechecked after survivor verification.
A replaced source or receipt, or a source that reappears during interrupted
cleanup, fails closed. The existing dry-run default, minimum receipt age,
independent retained-device requirement, expected digest and separate
retention authorization remain controlling. This does not add automatic
deletion, authorize key retirement or establish actual independent custody.


Archive hashing and manifest verification now also compare the open
descriptor against the current filename and directory identity. Complete
archive verification rechecks both named objects after hashing, and
redundant-copy cleanup verifies the retained identities again before
removing a source. These checks do not establish remote immutability or
eliminate the need to quiesce noncooperating processes in approved custody
directories. Do not acknowledge a copy or remove a redundant archive if
verification reports a changed name, directory or retained copy.


### Worker class fairness during mutation admission

The aggregate cap stays 64, with the ordinary mutation cap of 60 and
login cap of four. The shared pool has 61 slots; order processing,
support triage and exception scanning each have one separate worker
slot available when the shared pool is full. Each authenticated worker
class is bounded to 16 concurrent requests across both pools, preserving the
existing 1–16 worker concurrency verification range. Only
recognized POST worker routes with exactly one valid credential qualify.
An ordinary request cannot acquire a reserved slot. Slots are released on
completion, cancellation, timeout and failure. This is process-local
admission protection, not a distributed fairness or latency guarantee.
The concurrent ASGI regression holds 60 actual intake calls open, admits
all three worker classes, rejects excess traffic, cancels and replaces
one reserved call, and verifies recovery. Keep actual HTTP/n8n workload
and approved deployed capacity validation separate.

The fixed-label private `popify_mutation_admission_active` gauge reports
actual acquired mutation slots per process (ordinary, orders, support and
approvals), including the body-read interval. Saturation and recovery tests
check all four values and their return to zero.

The disposable PostgreSQL identity verifier now uses actual ASGI HTTP routing
to hold the full ordinary budget, then processes committed synthetic orders,
support and exception work through the authenticated worker endpoints. It
checks exactly-once records, pending human approvals, absence of unintended
execution and zero active slots after recovery. This is complementary to,
not a replacement for, the unchanged real-network scheduled n8n profiles
and approved deployed capacity measurement.

The approval-page browser scan found a WCAG 2.2 target-size violation on
the two top toolbar links. Preserve their minimum dimensions and separation
when the header wraps; the browser regression checks the actual target
rectangles and retains the full axe, reflow and spacing assertions.

An intermittent overload run observed a 4.53-second first acknowledgment
inside the API while subsequent acknowledgments were fast. The original
500 ms p95 assertion remains unchanged, including the first actual receipt.
ORM mappings are now configured before lifespan readiness, and newly
committed signed receipts record fixed monotonic stage durations in existing
private request logs: admission/body, worker/dependency wait, validation,
connection/replay lookup, insert, audit/commit and response headers. No
customer fields, delivery IDs or raw signatures are logged by the timing
projection. Missing/invalid chronology is reported as unavailable, not zero.
These diagnostics isolate cold-start and runtime causes; do not infer a
specific cause or resolution from a successful repeat alone.

The scheduled workload CI artifact also contains `webhook-timing.json` with
identifier-free first and slowest observed 202 signed receipt phase timings.
A successful workload must have one valid timing observation per new order;
missing or inconsistent observations fail the diagnostic check separately.
On a failed workload the collector still preserves available observations.
These are server-side completion-order timings, not a replacement for the
existing network acknowledgment measurements or a root-cause conclusion.


The cold-receipt-startup CI job recreates the API process six times against a
disposable PostgreSQL database, keeping n8n stopped for this isolated check.
It sends the first actual signed order immediately after Compose health,
verifies an exact duplicate and independently queries the saved receipt and
audit events. Each recreated container must emit exactly one valid 202 timing
observation. The aggregate first-receipt p95 must meet the unchanged 500 ms
limit; with six samples the nearest-rank p95 includes the slowest. No receipt
is discarded or retried for timing. The artifact retains observations even
when the check fails. The eight original scheduled n8n profiles still run
separately; the isolated startup drill does not establish a deployed SLA or
prove the historical latency excursion's cause.

### Independently check the fixed workload evidence package

Successful scheduled-workload jobs bind their two diagnostic files to the
actual checked-out merge revision, workflow run ID, run attempt and fixed
profile with SHA-256 digests. A failed workload still preserves available
logs but does not publish a success manifest. An independent reviewer should
select the actual tested merge SHA and run/attempt from the trusted GitHub
run record, download the eight ZIPs without extracting them, and run:

```sh
python -m scripts.workload_evidence verify --revision FULL_TESTED_SHA \\
  --run-id RUN_ID --run-attempt 1 scheduled-workload-*.zip
```

When specific jobs were selectively rerun, specify their independently
verified attempt using `--attempt PROFILE=NUMBER` for each override. The
verifier refuses missing/duplicate profiles, unexpected archive members,
wrong revision/run/attempt, altered bytes, mismatched profile counts and
receipt evidence, and violations of the existing workload limits. It does
not extract ZIP members or export raw log lines. Earlier unbound artifacts
remain historical evidence and cannot satisfy this new consistency check.
The manifest is not a signature or independent proof of CI authenticity;
use the trusted run record, all original jobs and independent review.
The output is repository evidence only, never operational acceptance.

Recovery key-usability checks now require the actual GnuPG decryption-key
status to match the catalog's declared encryption subkey or its primary
fingerprint, in addition to successful decryption and ciphertext integrity.
This applies to the PostgreSQL base, every WAL/history member, and the n8n
and configuration components. A keyring containing another working secret
key is not proof that the selected recovery key works. No plaintext, key
fingerprints or raw GnuPG status is published. Keep the original and rotated
recovery sets intact; investigate a mismatch on the approved custodian before
considering retirement. The change does not authorize a restore or key change.

### Read-only restricted staging configuration preflight

Before a separately authorized deployment, render the three existing Compose
files with the intended private configuration and pipe the JSON directly into
`python -m scripts.staging_preflight` (use shell pipefail). Do not save or upload
the rendered configuration: it contains credentials. The preflight checks the
fixed loopback-only restricted profile, service/network membership, API process
isolation, owner/runtime credential separation, worker settings and expected
mounts. Non-loopback operator bind or custom topology requires a separately
reviewed verification procedure rather than relaxing this check. It never starts
containers, contacts a database, approves a deployment or proves TLS, image,
mount-source contents, effective permissions or actual firewall isolation. The
existing disposable restricted staging exercise invokes the same verifier on
actual rendered Compose JSON before provisioning the runtime role.

The read-only private HTTPS boundary check is available as
`python -m scripts.verify_private_boundary --ca /approved/path/tls.crt --confirm-approved-target`.
It targets only localhost:8444, validates TLS and fixed public/private route
responses, performs no login or mutation, and emits only fixed paths and
issue codes. The disposable restricted staging exercise uses it after API
replacement. A pass does not verify firewall reachability from other hosts,
actual role revocation, deployed image provenance or approve release.
The configuration preflight rejects host device/volume inheritance, lifecycle
hooks, preview overrides and dispatch without a worker origin.

Manual ID-only acknowledgement is retained for legacy unbound outboxes.
Once HTTPS receiver selection is durable, use the selected relay and exact
receipt verification; the CLI will not discard its events by ID. Escalate
receiver outages independently; do not delete selection or retry files.

The scheduler watchdog can publish a separate durable escalation outbox using
`--escalation-outbox-file /approved/independent-private-directory/outbox.json`.
It must not share the primary directory or alias selected evidence. An
unavailable observation opens a fixed critical event; attention alone cannot
resolve it. Only a healthy observation resolves it. Relay this outbox using
an independently approved receiver/owner and monitor that delivery separately;
local durable publication does not prove independent host, ownership or receipt.
Neither watchdog publication nor escalation delivery acknowledges primary events.
Missing durable selection invalidates previously bound HTTPS receipts and
cannot be silently recreated from a receipt. Preserve the original files and
obtain independent recovery review rather than resetting receiver state.

A definite provider nonexecution retry-after remains a lower bound even when
the automatic retry budget becomes exhausted. An explicit operator requeue
cannot waive it. No live provider adapter is registered.
Use a dedicated escalation outbox: publication rejects unrelated pending or
active alert codes atomically and rejects aliases involving state, retry,
receiver, heartbeat or lock files, including selected history inputs.


The recovery workspace includes scope-blocked fresh queued inquiries and receipts,
not just failed retries. It classifies them as blocked, preserves existing
uncertain-outcome reconciliation and removes unavailable retry controls.
Inspect saved history and independently verify the store and intake evidence;
never rebind legacy records simply to release a queue. Synthetic restricted
runtime verification also explicitly denies business-table deletion and truncation.


Newer partial signed order receipts now update only the supplied business
facts. Omitted fields are not cleared or replaced with normalization defaults;
explicit supplied values retain the existing normalization rules. The latest
minimized signed payload stays separate from the accumulated order facts.
The existing strictly increasing source timestamp still governs updates;
older receipts are retained and ignored, not merged retroactively. Equal-time
conflicts, exact replay, selected-store restrictions and human evidence
freshness checks remain unchanged. This is the local partial-receipt
interpretation; confirm the actual development-store payload contract
before external acceptance.


The trusted privacy inventory optionally accepts `--check-payloads` to
classify historical delivery and order payloads as empty, minimized,
containing excluded fields, or invalid. It reads one repeatable-read
snapshot, refuses more than 50,000 rows or eight million serialized
characters per table, and emits aggregate counts only. An exceeded bound
or failed read produces no partial report. Use this to identify the need
for a separately authorized legacy-data review; do not treat a minimized
payload as anonymous or any cohort as eligible for deletion. No history,
replay keys or business records are changed.

A pending reply for an unlinked inquiry can now offer a newly verified
first order link to an authorized reviewer. The reviewer must explicitly
confirm the displayed candidate; the transaction rechecks the same
candidate under the lifecycle and order locks and creates a new pending
approval, not a decision or execution. Existing linked inquiries are not
silently reassigned. A changed match or observed candidate is refused;
original evidence and the separate human approval requirement remain.
