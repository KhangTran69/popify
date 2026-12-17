# Operational handover — single-store mock staging

## Scope and evidence
PoPify runs FastAPI, PostgreSQL and three scheduled n8n workflows. Keep customer messaging, refunds, cancellations and other external actions simulated. This runbook is for an approved private staging host or a disposable development stack, not a public service. Never use real customer data in CI or demonstration fixtures.

Before handing over, record the exact revision and CI run, image versions, approved host/network, named administrator and backup-key custodian, escalation contact, restore evidence and any unresolved gates in RELEASE_GATES.md. Do not place passwords, private keys, tokens, customer records or backups in Git or CI artifacts.

## Start and verify
1. Review the PR and require every exact-head CI job to pass. Review migration changes and dependency updates; do not merge automatically.
2. Follow OPERATIONS.md to provision unique secrets and the private TLS profile. Keep API, n8n and PostgreSQL ports private and confirm the separate data, worker and operator networks. Use the trusted CLI to provision separate operator accounts. The staging profile remains mock-only.
3. Verify /live, /ready, signed-intake boundary (disposable environment only), managed login/role permissions, session revocation, and the Operations screen. Confirm actual scheduled worker polls, no unresolved queue failures, and no external provider calls.
4. Configure the approved scheduler and local alert outbox; test opened, reminder and resolved notifications with the approved relay, deduplicating event IDs. Confirm escalation on monitor unavailability or a full outbox. Do not mark alert delivery verified based solely on local output.

## Routine operations
- Daily when staging is in use: inspect readiness, last worker poll/completion/failure, due versus scheduled queue counts, unresolved outcomes and pending human review. Review failed/ambiguous records in Recovery.
- Weekly: review access, outstanding approvals, failed CI checks, dependency updates and log/backup retention. Revoke unused sessions and accounts through approved controls.
- Monthly: record measured queue p95, backlog, HTTP acknowledgement, availability observations, cost and maintenance work. Review security findings and alert noise.
- Quarterly or after material schema/workflow changes: perform isolated encrypted PostgreSQL and n8n restoration, test key recovery and measure RPO/RTO; repeat keyboard, screen-reader and representative workload checks.

## Incident handling
- Database unavailable: stop accepting success assumptions; check /live versus /ready, database connectivity and schema. Signed senders retry the same delivery ID. Do not create new IDs to bypass idempotency.
- n8n stale or failed: inspect private execution logs, database health and configured worker secret; verify durable backlog and restore the existing scheduler. Do not replay an uncertain provider action.
- Provider outcome uncertain or disputed: retain the original attempt, gather evidence and record an authorized reconciliation. A confirmed nonexecution may require a fresh reviewed approval; never modify the original audit trail.
- Authentication incident: revoke affected sessions, disable compromised accounts, preserve at least one authorized administrator, rotate affected secrets under change control, verify access denials and record incident evidence without raw payloads.
- Restore: isolate the target, keep originals intact, verify archive provenance and matching n8n key/image, invalidate restored sessions and confirm migration/sequence integrity. Use the disposable CI drill as a reference, not as a production restore command. Reconcile external state before any separately authorized live action.

## Release / rollback
Take verified encrypted backups before changes. For a compatible code-only rollback, use the previously reviewed image/revision after checking schema compatibility and exact migration ledger. A newer or gapped ledger is rejected; never edit it to force an older image to start. For incompatible schema changes or data corruption, recover to a separate target and validate before switching traffic; do not run reverse SQL or overwrite the only backup. Record actual rollback/restore outcomes and communicate unresolved risks.

## Conditional work still requiring approval
Approved notification destination, real host and certificate, independent security review, backup custody/offsite/PITR, approved privacy/retention policy, representative merchant traffic and usability evidence, manual accessibility review, Shopify development-store and provider sandbox access. Commercialization, shared multi-store operation and live financial actions remain outside this mock staging scope.

For the local alert scheduler, treat monitor exit 2 as an unavailable snapshot, state failure or overdue delivery handoff; inspect the structured status and handoff fields. Route that escalation independently of the ordinary alert relay so a stalled receiver cannot suppress its own outage. The proposed unacknowledged age threshold is 900 seconds until the designated owner approves a different value. Use database-independent --list-pending to drain and acknowledge existing event IDs after durable delivery; do not delete the outbox to clear the alarm.

Verify the ingress plane contains only the gateway and that all three API-attached networks are internal. The mock-only API must have no ordinary IPv4 default route. Use the actual host firewall and container network evidence during handover; do not expose the API or attach a general outbound network to enable live integrations.

The migration runner now bounds PostgreSQL lock waits to three seconds, reports applied migrations only after commit, and fails closed if another startup holds the migration lock. The disposable migration verifier uses the production runner to install an older ledger, seed a synthetic order, attempt an invalid multi-migration upgrade and prove both DDL and ledger rollback, then upgrade successfully with the original files and repeat startup. It also verifies recovery after a contended migration lock. A failed migration is not permission to modify the ledger or reverse production SQL; retain the previous reviewed image and use the existing authorized rollback procedure.

For the disposable managed-identity run, retain the aggregate SYNTHETIC PILOT EVIDENCE output alongside the exact revision's CommerceOps result. It exercises an explicit bounded synthetic cohort and excludes missing or contradictory evidence from successful outcomes and elapsed samples. Do not use it against a live or merchant database. For a later authorized pilot, collect a separately agreed active human handling-time baseline and outcome/error rubric; the automated elapsed intervals are not that baseline.

Migration 0010 adds only the scoped event lookup index. The disposable upgrade verifier additionally installs the actual 0009 ledger, creates a synthetic managed reviewer and revokes an earlier session, completes a mock inquiry and leaves another queued, then upgrades with the bundled runner. It checks old-bundle incompatibility, preserved revocation and current session role, durable evidence and one successful execution, request-key replay, and resumed pending review. The full-stack recovery exercise also seeds a completed synthetic action before source loss and verifies its evidence, stable request key, single decision and attempt after restoration and resumed polling. Neither exercise establishes an authorized production upgrade or restore. Managed identity CI uses an explicitly synthetic signing fixture in its isolated PostgreSQL verifier; no external credentials or destinations are required.

The container startup command now runs `python -m scripts.migrate --startup` before starting the API. The same production configuration validator runs before any startup DDL and again at application lifespan entry. Invalid cookies, identity mode, environment, allowlist or credential configuration must not advance the database ledger. Optional integration credentials, when configured, must not equal the application, worker or encryption secrets or one another. The disposable PostgreSQL exercise confirms an invalid configuration leaves the populated older ledger and order intact, then corrects configuration and runs the actual startup migration twice. The standalone migration command remains available for explicitly approved offline recovery; it is not deployment authorization.

Managed PostgreSQL API startup independently checks the exact bundled migration ledger, including when the API is started directly without the container migration command. Missing, older, newer or gapped ledgers must prevent startup. Run the existing disposable PostgreSQL migration verifier to exercise these cases and successful startup after a compatible upgrade; this is a startup check, not a guarantee that mixed-version processes may safely share a database during a rolling deployment. Stop the old services before an incompatible schema change and follow the isolated rollback or restore procedure above.

The n8n startup entrypoint waits for the API container health check (database connectivity and completed API startup, not the presence of a provisioned administrator). Workflow installation keeps the existing completed bundle marker and records a durable pending bundle marker before importing. An interrupted import or publication may resume only with the same bundle, and retains the original pre-update workflow export. If a different bundle is supplied while an update is pending, startup refuses it. Restore the original bundle and resume, or follow the approved isolated full-stack restore procedure; do not manually clear the pending marker to force another revision. The workflow export is local private state, not an encrypted offsite backup. Do not start multiple n8n instances against the same SQLite volume. The disposable CI exercise interrupts real workflow import, resumes publication and then exercises actual scheduled processing; it does not establish compatibility with arbitrary n8n releases.

Support queue and detail pages now distinguish a currently verified order link from historical context. The console uses the same reference, email and single-store matching rule as the approval lifecycle. If a link becomes invalid, the old draft and approval evidence remain historical, the current order link/state are withheld, and the operator sees a status message before proceeding to the existing fresh-review workflow. The disposable signed-update regression and managed keyboard/browser exercise cover this presentation boundary; they do not create new tenant or role isolation guarantees.

## Restricted PostgreSQL runtime login

The runtime grant contract in `scripts/runtime_role.py` is an opt-in preparation for separate migration and application credentials. Provision an unprivileged login using an approved database administrator, with no inherited roles, object ownership, database/schema creation privilege or grant options. Use a dedicated PoPify database and an explicitly selected schema. Run the current migrations with the migration owner, then use that owner connection for `python -m scripts.runtime_role <runtime_login> --schema <schema>` to check the grants or add missing grants with `--apply` after approval. The command refuses unexpected objects, incompatible ledgers and excess effective permissions instead of silently revoking them. It does not create accounts or manage passwords.

For a separately approved split-role deployment, run startup migration as the migration owner in an isolated job, then launch the API using only the runtime login and the existing Uvicorn command (without the default migration entrypoint). The application still checks the exact migration ledger before accepting traffic. Keep the owner credentials out of the application container and verify the actual host, search path, grants, backup/recovery procedures and full operational journeys before activation. The existing Compose defaults remain unchanged; this is not production activation or proof of database-wide isolation. The disposable managed-identity CI command exercises a distinct login and verifies its allowed persistence and prohibited history/DDL mutations, followed by signed intake and replay, support queue processing, managed review authorization, exactly one mock execution, readiness and private metrics using that same login.

The opt-in `REQUIRE_RESTRICTED_RUNTIME=true` setting makes the standard container launcher skip migration startup entirely and makes the API lifespan independently verify the actual authenticated login, current schema, exact migration ledger and effective runtime grant contract before serving traffic. A migration-owner or excessively granted connection is refused. Direct Uvicorn startup performs the same checks; the explicit `scripts.migrate --startup` command refuses restricted mode. The legacy default remains unchanged. Use a separately provisioned runtime-only database URL and a separate approved migration job; never provide migration-owner credentials in the API environment or reuse the existing owner-password Compose interpolation for a split-role deployment. The opt-in mode does not provision accounts, modify grants, approve a deployment or continuously attest grants after startup. Restore and upgrade rehearsals must reverify the role before resuming service.

The optional third Compose overlay `deploy/restricted-runtime.compose.yml` supplies the runtime-only environment and requires an explicit `POPIFY_RUNTIME_DATABASE_URL` override without inheriting the database-owner password from the base file. Review the separate environment file and grant contract before use; perform migrations through an independently approved migration connection. Require successful disposable private staging validation at the reviewed revision, including resolved configuration checks, actual container identity and protected HTTPS continuity. Separate owner/backup credentials, restore and upgrade coordination, independent review and approved deployed evidence remain required before activation.

When monitoring is in use, schedule the independent watchdog separately from the producer and relay, and record its actual alert route and owner. Test both a stopped producer and an idle stopped relay; a clear outbox alone does not prove liveness. For a recovery rehearsal record the last verified data point, source-loss time and service-verification time separately. Preserve actual recovery evidence and scope; never substitute the start of the restore command for the onset of the measured outage.

During approved recovery operations, maintain the independently held stack digest and verified point time in a private witness. Check receipt freshness, point age and independent key usability separately. Configure the required evidence alerts only after the corresponding approved custodian checks and independent escalation path are operating; do not use synthetic or filesystem timestamps as deployed recovery evidence.

For the M15/M18 monthly review, use the bounded operating-cost assessment in [pilot readiness](PILOT_READINESS.md) to distinguish known subtotal, complete operating expenses, maintenance effort and agreed same-period budget/capacity. Unknown expenses or incident effort remain unmeasured; the tool does not infer zero, annualize estimates, allocate individual wages, or approve expansion. Assign actual owners, verify coverage and independent evidence, and record unresolved resource constraints before the decision.

For monthly operational review, the optional watchdog history distinguishes observed healthy, attention and unavailable intervals from missed observations. Select the approved reporting window and schedule, preserve previous files when starting a new window, and review independent availability/alert receiver evidence alongside the aggregate summary. The history does not prove continuous uptime or constitute an SLA; owner and independent evidence review remain mandatory.

When reviewing notification delivery, distinguish scheduler heartbeat, observed receipt kind/age, backlog and actual independent receiver evidence. The optional delivery observation does not establish continuous reachability. Agree acceptable observation age and handling of quiet periods before enabling the watchdog requirement; use a separate outbox for a changed receiver identity.

During approved audit custody reviews, compare against the explicitly selected checkpoint authentication held separately by the custodian. Do not accept an older valid checkpoint as a replacement for the selected baseline or discard previous integrity findings on unavailable evidence. A matching supplied anchor is a prerequisite, not independent custody attestation.

Where the owner requires receiver-specific evidence, configure the private endpoint-binding key on the relay and an independently supplied approved URL/key on the watchdog. Verify the aggregate result without exporting the binding or destination. A matching observation is still not an external availability or escalation attestation.

For a stricter session policy or approved incident revocation, coordinate
private maintenance access and the recovery owner, preview the aggregate
session-revocation operation, and apply only after explicit authorization.
Retain the audit events and login failure budgets. Verify a prior cookie
is denied and a newly authorized sign-in receives the configured policy.
This does not cancel an already committed mutation or disable an account.

For a policy-bound watchdog history, select the observation window, outbox,
age limits and required receiver evidence together. Use a separate private
32-byte history key and independently held expected binding. The watchdog
rejects changed policy or source rather than mixing it into the old history;
reporting also requires the selected expectation. Legacy history remains
explicitly unbound and cannot be upgraded in place. Retain previous windows.
A matching policy is not evidence of independent ownership or continuous uptime.

Prepare the selected binding using the exact approved watchdog command
(with its complete history window, age settings, outbox and any receiver
binding), plus `--history-policy-key-file KEY --expected-history-policy-file SELECTION`
and `--publish-history-policy --confirm-approved-history-policy`. This
publishes only the opaque selection without observing or mutating scheduler
state, refuses overwrite, and does not establish approval itself. Remove the
two publishing flags when recording. To summarize, use
`python -m scripts.watchdog_history HISTORY --expected-policy-file SELECTION`.
Keep the selected file separately held; this binding checks policy consistency,
not authenticity of all history observations or independent custody.

Bound HTTPS relay mode now durably selects its receiver before the first
attempt. A different receiver/key or unbound relay cannot replay that
outbox, even after interruption or complete drainage. An unresolved legacy
retry cannot be assigned a new selected receiver; reconcile it with the
previous authorized destination before migration. Bound delivery receipts
cannot be overwritten by generic or different-receiver observations.
The watchdog reports a mismatched/missing expectation as unavailable for a
selected receiver. Preserve the original outbox and receiver selection;
use a distinct approved outbox for a new receiver, not manual state deletion.
No external receiver is contacted by these synthetic regressions.

The bound retry marker also records the receiver binding before any delivery.
Removing only the selection file cannot make an interrupted bound event
eligible for an unbound or different receiver. Missing selected state fails
closed; recover the independently retained selection using the approved
incident process. This is local continuity protection, not protection
against arbitrary replacement of every private state file.

Once a PostgreSQL or full-stack recovery health receipt is generation-bound,
publication without a binding key fails closed instead of overwriting it
with a generic receipt. A new approved catalog may still publish a new
bound generation; the monitor must independently select that generation.
Keep the earlier selection and evidence. No key retirement, restoration,
or custody acceptance is performed by this safeguard.


New private watchdog policy selections include the independently chosen
window alongside the opaque policy token. Reports verify both against the
saved history; a changed scope, start, end or interval with an unchanged
token is refused. Legacy token-only selections remain readable and explicitly
report policy_window_verified=false. Preserve those files; do not infer
independent window verification from them. Neither format authenticates
every observation or establishes independent custody or operational uptime.

For a support request-key conflict, open the saved inquiry to verify its state.
If the typed content is genuinely a separate request, use **Prepare separate
inquiry**, review the preserved fields, then explicitly queue it. Repeated
preparation of the same conflicting content yields the same key while the
application signing secret is unchanged. Preparation alone records no case or
approval; the existing inquiry and history remain intact. Do not prepare a new
request merely to bypass a replay or a pending approval.

For an equal-source-timestamp conflict, the signed receipt is still processed
under the existing no-overwrite rule. The order and delivery histories now
record a conflict with only the differing supplied field names. Review the
saved source facts and the received evidence before relying on either version;
no automatic correction, provider lookup, retry or new approval is implied.
A strictly newer signed update still follows the existing ordering policy.

The mock-only provider boundary stores only fixed, state-specific result
messages. An injected adapter's free-text outcome is never copied into
execution details, failure messages, operator pages or audit evidence.
Invalid results remain ambiguous and blocked; the automatic retry budget,
prepared attempt checkpoint and human reconciliation behavior are unchanged.
Any future authorized provider sandbox must define a separately reviewed
structured evidence contract rather than pass raw provider responses into
these fields. This change does not authorize or register a live adapter.

For key rotation and independent recovery rehearsal, verify the exact selected
recipient against every encrypted component. Successful decryption by a
different key is a failed key-usability observation, not evidence of the
selected generation's recovery readiness. Preserve copies and use the
existing private alert and escalation path. Actual offsite custody and
measured host-loss restoration remain distinct acceptance requirements.

Run the read-only restricted staging preflight before any approved staging
change (see OPERATIONS.md). A verified report is configuration-only. Retain the
existing live boundary, identity, backup, rollback and independent review checks.

The overview links to the historical source-conflict receipt filter. Review
these processed receipts without altering their state or inferring an unresolved
case count; a newer signed event does not erase earlier conflict evidence.
Actual provider reconciliation remains an authorized external activity.

Optional external classification accepts only fixed generic missing-information
hints, in addition to the existing fixed greeting and local policy grounding.
Unexpected provider text fails back to local classification and cannot enter
new approval evidence via this field. Existing required order-match, item
and uncertain-classification guidance remains authoritative. This does not
make outbound customer text anonymous, authorize external AI processing or
change historical records; the separate privacy and processing approval gate
still applies.

Before approved private staging handover, run the read-only configuration
and HTTPS boundary checks, then retain the existing independent host,
firewall, identity, revocation and rollback observations. For a selected
HTTPS alert receiver, an ID-only manual acknowledgement cannot replace
verified receipt delivery; preserve the outbox and assign independent
escalation ownership when delivery is blocked.

Before independently approved single-store pilot enrollment, run the read-only
`python -m scripts.single_store_review` on the approved private database.
Inspect aggregate cross-store and dangling-subject counts; an empty or clean
report is not tenant-isolation certification. The retention inventory also
reports aged active work separately from existing approval/reconciliation
links. No count authorizes business deletion or cross-store data migration.
Investigate a mismatch without changing the allowlist or deleting history.

### Revision-bound manual acceptance observation capture

Use `python -m scripts.manual_observations describe accessibility` for the
fixed manual managed-role journeys (keyboard, screen reader, zoom/reflow,
spacing, contrast, focus, target size and accessible authentication).
Additional profiles: shopify_dev_store, provider_sandbox, host_loss,
pilot_enrollment and operational_handover. The final accessibility item
requires reviewing all remaining applicable WCAG 2.2 A/AA criteria; this
is not a substitute for that review or certification.

Prepare two separate owner-only directories: one capture directory and one
independently selected plan/seal directory. Use the full reviewed commit SHA.
The `plan PROFILE --revision SHA --scope operator_supplied --output PLAN`
command prepares the plan, not permission to conduct observations. After
separate approval, use `record CAPTURE --selected-plan PLAN CASE OUTCOME
--confirm-approved-observation` for each case; OUTCOME is pass, fail or
not_observed. Use status with the same selected plan; preserve failures and
unobserved cases instead of rewriting them. Use seal with --output SEAL
only after every planned case has a recorded outcome, then verify with
--selected-seal SEAL. Both independently selected files remain private.

The verifier checks exact plan/state bytes, completeness and fixed outcomes;
it does not establish the truth of observations, review of remaining WCAG
criteria, consent, external sandbox success, actual measured recovery or
staffing. Attach actual evidence to the independently owned private review
record, not Git or CI. No provider requests, credentials, personal names or
customer data are accepted by this capture tool. Synthetic plans must never
be substituted for actual operator observations.

When an explicit Shopify store is selected, background intake and delayed
order scanning do not claim old records from another store. Direct worker
processing and manual requeue refuse such receipts; already reviewed delayed
orders become stale rather than invoking an adapter. Existing records and
attempts remain intact. A fixed aggregate critical alert identifies scope
conflict; clearing the selected store does not resolve a known incident.
This is single-store processing protection, not tenant isolation or authority
to change the allowlist. Separately approved sandbox adapters may return a
bounded integer retry-after hint only for definite retryable nonexecution;
invalid or contradictory metadata remains ambiguous. The application retains
the existing attempt budget and records the deadline and safe hint. No live
adapter is registered or authorized.

New support intake records a single versioned store-scope digest in the
same transaction as the case, using append-only audit evidence. Queue replay,
separate-draft preparation, direct and scheduled triage, manual requeue and
approval freshness reject mismatched or inconsistent scope. Existing cases
without a binding are not silently assigned to an explicitly selected store;
legacy unconfigured mock development behavior is retained. Inspect aggregate
blocked-case counts before any authorized store configuration change. Do not
rewrite historical audit evidence or use another store selection to clear
blocked work. Historical review and uncertain-outcome reconciliation remain
available to authorized operators; this is not shared-tenant authorization.


An approval with a missing source stays in recovery as blocked; a decision
or retry cannot reconstruct a missing subject. The critical aggregate
approval-subject integrity alert remains active even when the historical
request is rejected. Investigate source integrity without deleting or
rebinding the approval, and keep an uncertain execution available for
reconciliation if its persisted contract is consistent.

A contradictory execution action or evidence hash now invalidates its
reconciliation evidence, including a previously confirmed non-execution
assertion. Do not append a new assertion, retry or create a replacement to
bypass this integrity failure. Preserve the original execution, review
snapshot, assertions and audit for independent investigation. Previously
supported legacy absent metadata remains distinct from a contradictory
record; no data migration or automatic repair is performed. The fixed
critical reconciliation-integrity incident remains available to the
durable monitor and relay. Actual provider-side proof still requires the
approved sandbox and independently reviewed evidence.

### Opt-in durable reference alert receiver

The repository now supplies a loopback-only TLS reference receiver for the
relay contract. In an isolated, disposable environment only, create an
owner-only receipt directory, use a private synthetic token file and a
test certificate/key, and run:

```sh
python -m scripts.alert_receiver --receipt-dir /private/test-receipts \
  --receiver-token-file /private/test-token \
  --cert-file /private/test-cert.pem --key-file /private/test-key.pem
```

The fixed route is `https://127.0.0.1:8443/alerts`. The sender verifies
TLS and the exact receipt digest. Use the existing relay confirmation,
CA file and durable receiver binding procedures on disposable outbox data.
The receiver accepts only canonical identifier-free events, checks the
idempotency key and credential, and uses immutable no-clobber publication
with file and directory fsync before acknowledging. Restart/replay
returns the same digest; conflicting bytes are refused. Storage failure
returns a retryable failure without acknowledging. This process does not
send notifications to people, implement a staffed incident response,
provide independent offsite custody, or claim availability on an actual
host. No public binding or deployment is authorized. A separately
approved and independently operated receiver, host controls, capacity,
retention, recovery and staffed response verification remain required.

### Alert handoff state during isolated host-loss recovery

Database/n8n recovery alone does not reconstruct an in-flight alert ID,
backoff deadline or selected receiver. The optional checkpoint procedure
captures the durable outbox and receiver/retry/delivery companions under
the relay and outbox locks. Use only private staging and record the digest
independently; encrypt the checkpoint through approved backup custody
before moving it off host. The checkpoint contains local alert text and
must not be published or placed in shared storage. Keep the recovery
key and approved receiver token/binding key separately. Do not restore
over an active outbox.

```sh
python -m scripts.alert_checkpoint capture /private/state/outbox.json \
  /private/staging/alert-checkpoint.json --confirm-private-staging
python -m scripts.alert_checkpoint restore /private/verified/alert-checkpoint.json \
  /private/new-isolated-state --expected-sha256 INDEPENDENT_DIGEST --confirm-isolated
```

The isolated output contains the original IDs, ordering, retry state and
receiver selection. Do not reconnect the relay until the selected
receiver and its durable receipt custody are independently reconciled.
Missing or conflicting bindings are not permission to choose a new
receiver; never generate substitute IDs for unresolved delivery. The
restore deliberately omits old heartbeat and health observations. Fresh
monitor and relay checks, an approved receiver, and the separately
authorized host-loss exercise are required before operational acceptance.

Restored alert state is held by a durable restore marker. Normal relays,
manual acknowledgement and watchdog delivery evidence fail closed while
held. After independent custody reconciliation, an authorized operator may
run the checkpoint tool's `authorize-resume` subcommand with the original
independently recorded checkpoint digest, the separately selected receiver
URL and binding-key files, and explicit receiver-custody confirmation.
For verified local-only custody, the separate local confirmation is
available; unresolved unbound attempts remain blocked. The command does not
contact a receiver, establish external acceptance or resume a scheduler.
A fresh successful matching receipt is required for observed delivery.

### Separate timing-blind rubric assessment

After the original preregistered capture is finalized and sealed, use a
distinct private reviewer directory and independently selected plan/export
seal. The reviewer is given only cohort slots, not duration or original
error labels. Under the approved protocol, a separately assigned person
assesses each corresponding authorized case:

```sh
python -m scripts.pilot_error_review PRIVATE_REVIEW \
  --expected-plan-file SELECTED_PLAN --expected-export-digest-file SOURCE_SEAL prepare
python -m scripts.pilot_error_review PRIVATE_REVIEW \
  --expected-plan-file SELECTED_PLAN --expected-export-digest-file SOURCE_SEAL \
  assess order_review baseline 1 ok
python -m scripts.pilot_error_review PRIVATE_REVIEW \
  --expected-plan-file SELECTED_PLAN --expected-export-digest-file SOURCE_SEAL \
  seal --output INDEPENDENT_REVIEW_SEAL
```

All preregistered slots must be assessed before sealing. Use the existing
selected plan, source digest and protocol flags to evaluate the original
export with `--independent-error-review-file`, `--expected-error-review-digest-file`
and `--require-independent-error-review`. Disagreement, missing assessments
and privacy suppression fail the optional required review mode. Neither
artifact is modified. A matched result is consistency evidence only:
verify actual independence, consent, slot mapping and representative case
assignment separately. No real merchant collection is authorized by this
procedure.

### December 14 reconciliation

Main advanced to `ae0bba9` by merging #127; its tree is identical to
validated #127 (`608cf52c20f195ad33890ba598ccd9142b5dbf06`).
The consolidated candidate retains current main ancestry and preserves
all dependent contributions without rewriting histories.

- #133 `20fc15b`, [49083460450](https://github.com/KhangTran69/popify/actions/runs/49083460450):
  17/17 jobs plus autofix, 823 tests, 91.14% coverage.
- #134 `a95c020`, [49084611258](https://github.com/KhangTran69/popify/actions/runs/49084611258):
  17/17 plus autofix, 825 tests, 91.15% coverage.
- #135 `84429eb`, [49084639329](https://github.com/KhangTran69/popify/actions/runs/49084639329):
  17/17 plus autofix, 826 tests, 91.14% coverage.

#125–135 have 187/187 successful jobs at their recorded heads and are
prepared for independent review (the actual merge of #127 is separate).
#136 `3d7a6e4` had 831 passing tests at 91.14%, 16/17 jobs with
receiver formatting failure. #137 `bf1c740` had 833 passing tests at
91.14%, 15/17 jobs; #138 `e50ca9b` had 15/17 jobs. The two latter
Compose runs passed database unavailability and recovery assertions but
failed final cleanup because the restore-marker read introduced
`.restore.json.lock` in the disposable directory. The explicit cleanup
now removes that exact lock, asserts no restore state was published,
and still requires the directory to be empty. Corrected reported lint
including the pilot test closure. New revisions require CI.

Restored outboxes now require receipt-verifying retry delivery, reject
direct relay and ID-only acknowledgement, reject non-head pending retry
metadata, and refuse to authorize unbound HTTPS evidence as local custody.
Resume revalidates all checkpoint companions under the relay lock.
The original 13 entries, seven decision gates, coverage, latency,
recovery and accessibility thresholds remain unchanged. Independent
receiver custody, authorized offsite recovery, external integration
and actual merchant participation remain external acceptance dependencies.

### Reference receiver receipt custody recovery

The sender checkpoint is not a backup of the independently operated
receiver's receipts. The optional reference receiver checkpoint tool
captures only canonical privacy-bounded final receipts under the receiver
publication lock, rejects unknown/interrupted artifacts and verifies
the selected receiver binding. Keep the plaintext snapshot in private
staging outside receipt storage. Record its digest separately and use
the approved encrypted custody process before moving it off host.

```sh
python -m scripts.receiver_checkpoint --receiver-url-file SELECTED_URL \
  --receiver-binding-key-file SELECTED_BINDING_KEY capture RECEIPTS SNAPSHOT \
  --confirm-private-staging
python -m scripts.receiver_checkpoint --receiver-url-file SELECTED_URL \
  --receiver-binding-key-file SELECTED_BINDING_KEY restore SNAPSHOT NEW_RECEIPTS \
  --expected-sha256 INDEPENDENT_DIGEST --confirm-isolated
```

The restore verifies every original canonical receipt, creates a fresh
private directory and checks the complete inventory before publication.
No receiver process is started or contacted. Reconcile actual custody,
approved endpoint, receiver credentials, encryption/key availability,
and independent sender and receiver recovery points before any authorized
restart. The sender's separate restore hold remains required. Synthetic
tests simulate loss of both receipt and outbox storage after a committed
receipt but before its acknowledgment, and verify replay of the exact
same event rather than another immutable receipt. This is not operational
RPO/RTO, actual offsite custody or staffed response evidence. The
checkpoint is intentionally bounded; investigate incomplete/unknown
storage and capacity before expanding the approved reference profile.

Sender checkpoint capture and isolated publication additionally recheck the
owner-only source and destination directory identities at their custody
boundaries. A directory replacement during capture or before publication
invalidates the operation; investigate the original private state before
retrying. These local checks do not replace independent custody verification.

### Coordinated local reference receiver recovery

For a dedicated local reference receiver, use the paired checkpoint tool to
hold the sender relay/outbox locks while reading the receiver's canonical
receipt inventory under its publication lock. Use separate private sender,
receiver and staging directories. The paired digest binds both snapshots.

```sh
python -m scripts.paired_alert_checkpoint --receiver-url-file SELECTED_URL \\
  --receiver-binding-key-file SELECTED_BINDING_KEY capture OUTBOX RECEIPTS PAIR \\
  --confirm-private-staging
python -m scripts.paired_alert_checkpoint --receiver-url-file SELECTED_URL \\
  --receiver-binding-key-file SELECTED_BINDING_KEY restore PAIR NEW_ROOT \\
  --expected-sha256 INDEPENDENT_PAIR_DIGEST --confirm-isolated
```

Restore publishes a new root with sender and receiver subdirectories only
after both component restores succeed. The paired sender hold cannot be
released through the standalone sender command. After independent custody
approval and while both components remain isolated and unchanged, run:

```sh
python -m scripts.paired_alert_checkpoint --receiver-url-file SELECTED_URL \
  --receiver-binding-key-file SELECTED_BINDING_KEY authorize-resume PAIR NEW_ROOT \
  --expected-sha256 INDEPENDENT_PAIR_DIGEST --confirm-approved-paired-custody
```

The command rechecks the exact restored sender state and complete receiver
inventory under their respective locks before releasing the hold. Changed
components require investigation; no service is started. Sender-only and paired
capture refuse an unreleased or inconsistent restore hold. Retain the original
independently selected checkpoint until custody is approved and the hold is
released; only then can the restored state be captured again. The bundle is private plaintext staging;
use approved encrypted independent custody before off-host transfer. This
local shared-lock procedure cannot coordinate independent remote hosts.

The independent watchdog now persists the separate critical escalation even
when selected receiver inputs or history recording fail. History validation
and publication precede healthy incident resolution. Escalation still rejects
aliases of the primary and selected inputs; a failed escalation itself returns
exit 2 for the independent scheduler. No actual staffing or delivery is inferred.

December 15 intermediate validation: #140 `61afd12` passed 845 regression
tests and #141 `6d6fdb4` passed 847; both reported 91.14% application
coverage. Six-round cold receipt p95 was 36.221 ms and 38.790 ms,
respectively. The initial coordinated recovery candidate `3574b9f` passed
850 regression tests at 91.14% coverage; its formatting failure was corrected
in `d04fa81` and incorporated into the dependent candidates. These are
revision-specific results, not complete new-head acceptance. See the
acceptance matrix for the still-running sustained jobs and decision blockers.


For the independent watchdog use one escalation outbox and one scheduler
ownership boundary. The per-outbox watchdog lock covers observation,
history recording and incident publication; an overlapping invocation
returns exit 2 without publishing stale observations or resolving an
incident. Treat that exit as a scheduler failure and investigate the
active or interrupted invocation using the existing independent escalation
procedure. The lock is local to the selected private filesystem and does
not coordinate different hosts.
