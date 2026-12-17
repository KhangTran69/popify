# PoPify acceptance matrix — December 9, 2026

Controlling requirements: [release gates](RELEASE_GATES.md), [roadmap foundation](ROADMAP_FOUNDATION.md) and [operational handover](OPERATIONAL_HANDOVER.md) as recovered at `d767206`, with subsequent human corrections. All 13 original acceptance entries and seven continue/defer/cancel gates remain controlling. This matrix records preparation, not approval.

## Exact-revision repository evidence

- Main `6ceca0cb` has the same tree as the validated #58 head `e376f30`. Subsequent reviewed contributions were integrated into stacked branches, not all into main.
- #82 `d4b3361`: [CommerceOps 48305488701](https://github.com/KhangTran69/popify/actions/runs/48305488701), 15/15 jobs and autofix, 593 tests, 89.83% coverage.
- #83 `ab53471`: [48307390843](https://github.com/KhangTran69/popify/actions/runs/48307390843), 16/16 jobs and autofix, 596 tests, 89.83% coverage.
- #84 `d78af1b`: [48307424419](https://github.com/KhangTran69/popify/actions/runs/48307424419), 16/16 jobs and autofix, 601 tests, 89.97% coverage.
- #85 `9882044`: [48308430094](https://github.com/KhangTran69/popify/actions/runs/48308430094), 16/16 jobs and autofix, 602 tests, 89.99% coverage. The duplicate burst measured 46.754 ms new acknowledgment p95, 48.101 s order queue p95 and 40.826 s support queue p95, with zero final backlog. Overload measured 54.546 ms acknowledgment, 87.696 s order queue and 40.970 s support queue p95, with zero backlog. Coordinated disposable restore measured 5 seconds verified point age at loss and 95 seconds loss to verified service. These are synthetic CI observations, not actual RPO/RTO or merchant acceptance.
- #86 `de3082e`: [48309867130](https://github.com/KhangTran69/popify/actions/runs/48309867130), 16/16 jobs and autofix, 602 tests, 89.99% coverage, expanded browser/spacing verification.
- #87 relative-interval measurement, #88 monitor/relay custody and the consolidated mixed interruption candidate are implemented but require their own exact-head and integration checks. Do not inherit earlier CI results as new-head evidence. Record the terminal runs on their PRs.

## All original release-acceptance entries

| Original entry | Implemented repository capability and evidence | Still required |
| --- | --- | --- |
| Code review | Reviewed stack preparation; #81–85 exact-head CI complete; new integrated candidate and regression checks | Complete current-revision CI, reconcile integration tree, independent review of code, migrations, configuration and security; no unresolved critical issue; explicit merge authorization |
| Identity | Managed PostgreSQL accounts, role checks, revocation, stale decision protection, restricted runtime role tooling, negative tests | Independent review, approved private HTTPS deployment, verified real access/revocation and break-glass ownership; MFA/SSO where required |
| Ingress | Separate signed webhook/private operator gateway, bounded body and concurrent mutation admission, trusted proxy, safe HTML/JSON errors | Approved certificate, firewall/topology and traffic-based ingress limits; verify actual host and rollback |
| Workflow correctness | Signed durable receipt, duplicate and stale event handling, competing workers, human approval, append-only audit/reconciliation, accessible correction, due retries; mixed interruption and subject-scoped audit history candidates | Independent review of mock behavior and exact-head interruption/approval evidence; approved external integration separately |
| Operational health | Queue/worker metrics and invalid timing alerts, durable local outbox, receiver binding and scheduler watchdog, stable private-state reader candidate | Complete candidate validation, independently owned receiver and escalation, actual delivery/recovery and staffed availability observations |
| Capacity | Eight scheduled profiles with actual HTTP/n8n, concurrent and duplicate bursts, original workload gates, mixed outage candidate | Verify new candidate, obtain approved representative aggregate arrival mix/topology and measure sustained deployed workload; normal p95 limits remain unchanged |
| Backup/recovery | Encrypted logical and physical PostgreSQL/n8n backups, WAL and descendant recovery catalogs, replacement key and coordinated restore exercises; measured synthetic objectives | Independent immutable offsite custody, key exercise, approved host-loss restoration and measured operational RPO/RTO; restricted replication action remains blocked |
| Privacy | Minimized payload, safe logs/errors, inventory, private evidence custody, optional AI authorization gate, disclosure suppression and candidate correlation-collision protection | Approved access, retention/deletion, incident and processing policies; no real data until authorized |
| Accessibility | Automated axe, 320px reflow, managed-role keyboard focus and correction checks; expanded all-violation and text-spacing candidate | Complete new browser checks; independently verify all relevant WCAG 2.2 AA criteria on approved staging with keyboard, screen reader, zoom and contrast |
| Shopify integration | Synthetic signed delivery, replay, concurrency, stale update and field validation | Authorized development store and real provider test receipts without actual customer/order information |
| Provider execution | Mock-only human-approved actions, stable idempotency, blocked uncertain outcomes and reconciliation | Separate authorized provider sandbox, least privilege, real provider idempotency/reconciliation; live financial/customer actions remain disabled |
| Merchant validation | Persisted synthetic lifecycle measures, privacy-bounded stratified comparable cohort calculator, relative active interval candidate excluding waiting and gaps | Approved controlled merchant participation, measurement method, comparable workload and independently assessed errors/feedback; proposed 20% median reduction remains unapproved |
| Multi-store/commercialization | Offline operating-cost and maintenance-capacity assessment and ownership procedures | Actual buyer demand, tenant-isolation design and verification, business/legal approval, sustainable cost and staffing evidence; separate authorization |

## Decision gates

| Gate | Original decision scope | Current status |
| --- | --- | --- |
| M1 — December 2026 | Baseline, risk register, prioritized backlog | Repository inputs prepared; formal decision and owner assignments open |
| M3 — February 2027 | Security, identity, reliability | Synthetic technical preparation; independent review and verified approved restore outstanding |
| M6 — May 2027 | Secure staging and operational readiness | Private disposable staging evidence; deployed verification, representative load, manual accessibility, authorized dev store and rollback outstanding |
| M9 — August 2027 | Controlled merchant pilot | Measurement/privacy prerequisites; no authorized participation or feedback claimed |
| M12 — November 2027 | Measured value and commercialization decision | No observed merchant outcomes or approved improvement target |
| M15 — February 2028 | Stabilization and expansion reassessment | Actual reliability history, risks and expansion decision outstanding |
| M18 — May 2028 | Sustainable operation, ownership and maintenance | Actual assigned owners, reviews, cost and maintenance evidence outstanding |

## Boundaries and technical continuation

Coverage at least 85%; signed webhook acknowledgment p95 at most 500 ms; normal queue waiting p95 at most 120 seconds; RPO at most 24 hours; RTO at most 4 hours; WCAG 2.2 AA; all original mixed and overload acceptance criteria. No extra technical check substitutes for these business requirements. The proposed at least 20% median active handling-time improvement requires explicit approval.

Independent engineering work includes resolving any new candidate failures, examining untested accessibility and integration paths, verifying representative failure and overload conditions, and addressing substantive findings. Do not claim independent scope exhausted from passing synthetic checks. Keep the modular monolith, single-store mock execution, privacy and evidence-bound human approval. Do not merge, deploy, process real merchant data, execute live provider actions, circumvent restricted replication or fabricate approvals.


## December 12 continuation

At the time this candidate was prepared, #93 had been merged to main
(`c0cb8da`), and #95 had been merged into the earlier integration branch.
The #96 head `83b0270` has 664 passing tests, 90.11% application coverage and
[16/16 CommerceOps jobs](https://github.com/KhangTran69/popify/actions/runs/48586259280)
plus autofix. These are the established baseline only. The continuation adds
independently selected pilot plan/export consistency, shared private input
custody checks for pilot, recovery and delivery evidence, and actual HTTP
arrival-start fidelity for synthetic representative workload preparation.
Require its own current-revision results and independent review. None of the
13 original acceptance entries or seven decision gates is marked externally
satisfied by these additions. See the existing matrix above for outstanding
approved infrastructure, custody, merchant, manual accessibility, security
review and operational ownership requirements.


The next recovery and monitoring candidate checks actual rehearsal validity
at monitor-read time, refuses mutable witness aliases, and prevents bound
HTTPS delivery evidence from being treated as generic delivery evidence.
These remain engineering prerequisites for operational health and backup/
recovery; actual independent custody, rehearsal, approved receiver and staffed
escalation are required separately. No gate has been advanced by this work.


The same candidate coalesces new durable arrivals during an active optional
dispatch into one bounded trailing notice, retaining the existing interval,
HTTP deadline, worker transaction limits and scheduled fallback. Validate
the current dispatch and fixed workload profiles before treating the
candidate as ready. No representative deployment or latency improvement
is claimed from the deterministic dispatch regressions alone.


The worker incident continuity candidate preserves known failures when the
current poll is stale, future-dated or disabled, and centralizes private
mutable health receipt identity checks across PostgreSQL, stack, audit
and retention health. Its regressions exercise the real database-derived
snapshot and durable alert transitions. No external availability or audit
acceptance is inferred.


PR #97 at `544fbff` completed all 16 CommerceOps jobs against main
`c0cb8da` ([48861377731](https://github.com/KhangTran69/popify/actions/runs/48861377731)),
with 677 tests, 90.11% application coverage and autofix. Sustained scheduled
p95 acknowledgment/order/support were 10.961 ms/57.696 s/48.257 s;
sustained dispatch were 10.018 ms/0.075 s/0.183 s. Both drained completely.
#98 and #99 are subsequent candidates; preserve their exact-revision
validation separately. This continuation adds zero-initialized queue
histograms, bounded timing labels, invalid acknowledgment diagnostics,
and consistent worker completion metrics with clock-integrity alerts.
No deployed monitoring, merchant participation or gate acceptance is inferred.


Finalized operator pilot evaluation now has an explicit mode that requires
both independently selected bindings, operator-supplied scope and comparable
complete measurements. Interactive capture rechecks its selected plan and
recording marker before finalizing. These are fail-closed engineering checks;
operator-supplied labels or local seals alone never establish actual
participation or independent acceptance.


PR #99 at `e01cacb` completed 16/16 CommerceOps and autofix
([48863387538](https://github.com/KhangTran69/popify/actions/runs/48863387538)),
685 tests and 90.14% application coverage. Sustained scheduled and dispatch
fully drained. #100 and #101 confirmed 687 and 690 tests, respectively,
at 90.24% coverage; several Compose jobs encountered Docker Hub token
500/504/timeout errors before service startup. No workload assertion was
weakened. The next candidate adds bounded CI image acquisition retries and
a fixed authenticated-worker admission reserve within the existing aggregate
mutation limit; require its own actual workload and integration checks.


The following monitoring candidate distinguishes an abandoned durable
in-flight relay attempt from an active relay without waiting on its lock,
escalates interrupted attempts independently of fresh heartbeat evidence,
and rejects scheduler state substitution during parsing. Existing
idempotency, backoff, queue and recovery objectives are preserved.


Standalone archive rotation now shares source/destination lifecycle locks
with retention cleanup. Retention inventories and rotation receipts use
stable private reads, and redundant-copy cleanup rechecks source and
directory identities before mutation. Require exact-revision CI and the
existing independent custody/key-recovery and approved retention exercise;
no actual archive deletion or key retirement is authorized by this change.


The next candidate partitions the existing worker admission reservation
among order, support and exception work, with an authenticated per-class
bound and simultaneous intake/cancellation regressions. Trusted CLI
account management also preserves the last administrator unless an
explicit emergency lockout is confirmed. No new operational authorization
or external acceptance is inferred.

Identity lifecycle continuation: trusted global session revocation is
preview-only by default, requires explicit apply confirmation, preserves
rate-limit budgets and writes attributable audit events atomically. Managed
account actions have contextual names and one-time committed feedback;
manual assistive review and actual approved session-policy changes remain
separate acceptance conditions.

Watchdog history can optionally bind a selected window to the monitored
outbox and age/receiver policy, refusing policy drift and unbound summaries
of bound histories. The actual independent receiver, observation scope,
operational owners and gate decision remain externally supplied.

The next operational candidate prevents changing a selected alert receiver
across an interrupted retry, refuses receiver-evidence downgrade, binds
watchdog policy windows, and prevents recovery health publication from
downgrading an existing generation-bound receipt. New catalog generations
remain possible under independently selected expectations. These local
engineering controls do not establish actual external receipt delivery,
independent backup/key custody, or measured operational recovery.

A new overload sample exceeded the original webhook p95 limit inside the API
(first acknowledgment 4.53 s). The continuation moves ORM mapper setup into
lifespan and records bounded commit-path phase diagnostics on actual new
receipts. Preserve the failed observation and verify the unchanged workload;
no root-cause or deployed capacity acceptance is inferred yet.


## Cold-start and independent-window continuation

At the observed checkpoint #100, #106 and #107 completed 16/16 CommerceOps
and autofix. #106's unchanged overload rerun passed at 41.833 ms
acknowledgment p95 (76.409 s order, 40.400 s support, zero backlog), while the
original 4531.949 ms sample remains an unexplained failure. #107's corrected
outage verifier passed at 3732cbe (719 tests, 90.60% coverage).
#108's earlier integrated 80172c2 tree passed 721 tests / 90.65% but retained
the old cleanup failure; its overload passed at 92.935 ms. The bounded log
tail retained only 10 of 18 receipt phases, so it is insufficient to diagnose
the first receipt. #108 and #109 now incorporate the cleanup correction.
Require terminal results on their actual current revisions.

This candidate adds six fresh-process first-receipt checks with durable
PostgreSQL receipt/audit verification, identical duplicate acknowledgment,
no unintended execution, and the existing 500 ms p95 limit. It preserves all
eight scheduled profiles and their assertions. It also compares new watchdog
history reports to an independently selected observation window, distinguishing
legacy token-only reports from verified windows. These changes advance
capacity, ingress, workflow correctness, operational health and privacy
preparation. Neither a green rerun nor a synthetic evidence artifact resolves
the historical latency cause or approves a release. All 13 entries and seven
decision gates above remain controlling, including separate review, approved
host/receiver/key custody, real Shopify development store, manual accessibility,
merchant participation, legal/commercial and sustainable ownership decisions.


The account administration form precondition now applies to every HTTP
client regardless of requested response format. Missing/stale versions
cannot change roles, revoke sessions or create a success audit event.
Regression checks retain unauthorized/CSRF rejection and verify that missing
versions leave existing sessions and role intact. The real PostgreSQL
contention verifier mixes HTML and JSON clients; private HTTPS staging
checks missing, valid and stale account versions. Trusted CLI boundaries
and last-administrator protection are unchanged. Current integrated tests
and independent security review remain required; no actual account change
or external identity acceptance is authorized.

The support conflict continuation preserves the saved inquiry and allows a
separate draft only after explicit operator preparation, with a stable opaque
key and no mutation until a later queue submission. The protocol-bound capture
candidate additionally binds the exact selected private measurement/rubric
document into preregistration, recording and finalized evaluation. Require
current-revision application, browser and evidence regression validation.
Neither synthetic handling-time records nor document equality establish
merchant participation, privacy approval or measured commercial value.

Equal-timestamp conflict handling retains the existing signed intake and
monotonic ordering rules while recording disputed field names in order and
delivery audit history. Regression and PostgreSQL concurrency checks must
verify the same winning facts, no second order and no unintended action.
An authorized development-store exercise is still required; synthetic signed
receipts do not prove actual Shopify timestamp semantics.

The revision-bound workload package provides executable independent checks
of all eight fixed profiles, the complete signed-receipt counts, existing
acknowledgment/queue limits, and the selected run, tested SHA and attempt.
It checks consistency of downloaded evidence, not provenance beyond the
trusted CI record or real merchant capacity. Require the exact candidate's
successful jobs and actual independently selected packages; do not reuse a
previous candidate's manifests as evidence of a new revision.

Provider preparation now restricts persisted outcome details to fixed
state-specific messages, retaining the built-in mock copy and all existing
execution/reconciliation semantics. Regression coverage exercises every
valid adapter result state and checks persistence and operator display.
Provider-specific sandbox evidence and authorization remain external.

The recovery-key verification candidate requires successful authenticated
GnuPG decryption by the catalog's selected primary key or actual encryption
subkey for each PostgreSQL, n8n and configuration object. A disposable
multiple-secret-key regression rejects the wrong selected recipient even
when ciphertext decryption otherwise succeeds. Require exact-revision PITR
and coordinated recovery exercise results; no external custody is inferred.

The restricted staging preflight provides a reusable read-only configuration
check for the fixed loopback mock profile. Its negative regressions and actual
rendered Compose validation are additional repository prerequisites, not
proof of deployment, host isolation, TLS provenance or operational approval.

Historical source-conflict discovery is available to the existing authenticated
operator roles through the overview and delivery queue. The filter is read-only,
searchable and paginated; it does not alter processing status, trigger retries
or claim provider reconciliation. Verify signed intake and managed accessibility
journeys at the candidate revision.

Optional model-result privacy now constrains missing-information hints to a
fixed enum and rejects arbitrary customer fragments or invented execution
claims before local persistence. Require the synthetic fallback and allowed
hint regressions. External AI remains separately gated; no external calls or
real-data processing are authorized by repository tests.

The deployed-boundary preparation adds a read-only localhost HTTPS probe,
shared with the disposable staging exercise, and restores explicit preflight
host-resource, lifecycle and dispatch drift checks. Bound alert delivery
cannot be bypassed by the manual ID-only acknowledgement CLI. These are
technical prerequisites; deployed topology, independently staffed delivery
and actual acceptance remain external.

Single-store scope inspection now identifies aggregate foreign-store orders,
receipts, linked support cases and approval subjects without emitting their
identities. Retention inventory includes aged active or unresolved work and
explicitly does not authorize deletion. This supports enrollment and retention
review but does not implement shared multi-store operation or prove isolation.

Manual acceptance capture now supports separate revision-bound plans for
accessibility, Shopify development store, provider sandbox, host-loss,
pilot enrollment and operational handover. Fixed check IDs and explicit
pass/fail/not-observed outcomes are immutable within a capture; selected
plan and final seal verify exact bytes, not external assertions. Actual
manual WCAG review, authorized sandbox observations, measured recovery,
participants, ownership and release decisions remain independently required.

Explicit selected-store processing guards now exclude foreign queued receipts
and delayed orders, prevent manual requeue and stale approval execution, and
publish a fixed aggregate critical alert without identifiers. The provider
result contract supports a bounded structured retry-after lower bound only
for definite retryable nonexecution. Invalid metadata remains ambiguous and
cannot trigger automatic retry. These are single-store/mock preparation;
shared tenant isolation and actual sandbox acceptance remain external.

Support inquiries now retain immutable intake scope through queue replay,
triage, manual recovery and approval freshness. Legacy unbound cases in an
explicitly selected store, or duplicate/conflicting bindings, require review
rather than silently acquiring another store's facts. Direct triage also
checks current locked state and retry deadline. Operational and retention
review expose only aggregate blocked-case counts. This requires full
regression and representative workload verification; actual tenant isolation
and legacy-data disposition still require separately approved decisions.

Operational continuation: missing selected receiver evidence is fail-closed
rather than repaired from an old bound receipt. A separate durable watchdog
escalation outbox retains its critical incident through partial recovery;
actual independent receiver ownership and delivery remain external. Provider
retry-after survives automatic exhaustion and remains binding on manual
requeue. These safeguards require their own exact-revision validation.


### Consolidated current-main candidate (December 12)

#121–124 completed 17/17 CommerceOps jobs each. #124 at `eacb97a`
([48910897297](https://github.com/KhangTran69/popify/actions/runs/48910897297))
passed 796 tests / 90.85% coverage. Six fresh starts measured acknowledgment
p95 44.353 ms; overload 38.288 ms, mixed 10.767 ms, and sustained dispatch
9.043 ms, with zero final backlog. The historical 4.53-second acknowledgment
cause remains unestablished. #125–126 extend selected-store and retry/receiver
safeguards; their exact-revision checks remain distinct. The consolidation
includes scope-aware recovery presentation and restricted-runtime deletion
regressions. The main tree at `3f5f335` equals the common
ancestor tree, so recording both parents retains main history without losing
content. Require all exact-revision checks and independent review. No original
acceptance entry or decision gate is satisfied by these synthetic results.


### December 13 continuation

#125 ([48913085706](https://github.com/KhangTran69/popify/actions/runs/48913085706)),
#126 ([48913165974](https://github.com/KhangTran69/popify/actions/runs/48913165974))
and consolidated #127 ([48913945036](https://github.com/KhangTran69/popify/actions/runs/48913945036))
completed 17/17 CommerceOps jobs each and autofix. #127 includes both predecessors
and main at `3f5f335`; the established intermediate result was 805 tests and
90.94% application coverage. Independent review and merge authorization remain
separate. #128's initial revision `5b8cc4d` ([49079741975](https://github.com/KhangTran69/popify/actions/runs/49079741975))
passed 805 tests, including its two new regressions, with two failures in
older orphan-source fixtures and a formatting failure (91.02% coverage).
Corrected fixtures provide real synthetic subjects without weakening recovery
guards. Require all checks at the corrected revision `28a8aff`
([49080291191](https://github.com/KhangTran69/popify/actions/runs/49080291191)).

The next candidate adds missing/unsupported approval-source integrity counts,
critical durable alert delivery and matching aggregate metrics, while preserving
historical decisions and uncertain outcome reconciliation. Reacquired delivery
failure locks recheck selected scope before retry bookkeeping. Cold-start
checks use processable synthetic order fields and verify minimized persistence,
without pre-warming with a write or altering the 500 ms threshold. The original
failed overload attempt (run 48894827184, attempt 1, job 150370481071) recorded
4531.949 ms client acknowledgment p95 and a 4530 ms server request following a
2 ms health check; the following new receipt was 4 ms. That historical log has
no phase breakdown. A successful rerun or fresh-process check establishes
non-recurrence under those observations, not the cause. The cold-start,
overload, mixed and sustained profiles remain distinct regression gates.

No actual external provider, receiver, merchant, offsite custodian, protected
host or release decision is authorized or demonstrated by this continuation.
The existing 13-entry acceptance table and all seven decision gates remain
controlling. Require independent review and authorized manual exercises,
including real development-store delivery, provider sandbox reconciliation,
WCAG 2.2 AA, host-loss RPO/RTO and merchant comparison before the respective
release decisions.

The corrected #128 revision `28a8aff` passed 807 tests at 91.02% application
coverage and static checks. Cold-start and PostgreSQL concurrency/PITR
checks also passed. The browser job reported an intermittent toolbar target
size assertion on the unchanged stylesheet. The follow-up `f1aa988`
explicitly waits for the approval destination's load event and measures
all actual target dimensions, preserving the 24 px threshold and adding
diagnostic geometry. This addresses a plausible navigation race; it does
not establish the original failure's cause. Require the new browser result
and the complete current revision's CI before readiness.

### Missing execution recovery continuation

A missing execution row does not establish nonexecution. Saved terminal or
uncertain claims and append-only attempt events now block related revisions,
manual retry and replacement when the execution record is absent. Workers
quarantine due work with missing attempt evidence without creating another
execution; historical claims and audit events remain intact. Recovery and
the operator detail identify the blocking approval, and an aggregate fixed
critical alert travels through the existing durable receiver contract.
Unsupported polymorphic subjects cannot enter manual retry. This is a
fail-closed repository safeguard, not authorization to repair history or
perform a live provider operation. Require exact-revision CI and independent
review, and retain all original release gates.

### Cold receipt and overload diagnostics refinement

New signed 202 observations distinguish entry into the admission middleware,
admission acquisition, body receipt/buffering, replay/routing, dependency
and worker wait, validation, transaction lock policy/checkout, delivery
lookup, event replay checks, insert, audit staging, commit and response
headers. This adds no SQL statement or synthetic prewarming write. On
PostgreSQL, the lock-policy step includes connection checkout; on SQLite
the first lookup can include checkout. Log collection retains phase maxima
and receipt ordinals as well as the first and slowest overall observations.
Cold-start reports retain phase maxima across the six fresh processes.
The 500 ms p95 threshold and complete-observation checks are unchanged.
Historical coarse logs remain valid at their recorded revision; do not
reinterpret them as fine-grained evidence or claim the original incident
has been causally resolved. No live credentials or external calls.

### Locked receipt and retry state

Receipt processing, failure recovery, duplicate lookup and manual retry
refresh locked ORM identities instead of relying on previously loaded row
attributes. The order update comparison refreshes the locked order, and
delayed scanning captures current locked facts. Explicit operator receipt
and support retry transactions also use the existing bounded lock policy.
A shared regression exercises two independent sessions in the isolated
PostgreSQL verifier and SQLite suite: after a committed newer receipt,
a stale session must neither process it twice nor overwrite its order
with an older timestamp, and must not claim a receipt whose store no
longer matches the selection. No source-row repair or real configuration
change is authorized. Require exact-revision tests and workload evidence.

### Contradictory terminal evidence

A surviving execution row is insufficient if its state contradicts a
terminal approval claim or an append-only success/ambiguous audit event.
The worker, replacement, retry, reconciliation, recovery view and durable
monitor now detect this contradiction. A queued record is blocked without
another attempt, and historical evidence is retained. The missing-record
incident code also covers contradictory records, with separate aggregate
counts. Existing valid nonexecution reconciliation still permits a
separately reviewed action. No historical data is repaired or live
provider operation authorized. Require exact-revision verification.

### Managed identity after business-lock waits

The ordinary managed mutation dependency already locks account and session
rows, protecting against concurrent role changes or revocation. Approval
decision, replacement, retry, reconciliation, manual receipt/support retry
and operator inquiry insertion now recheck the same managed session after
acquiring business locks, before changing the record. Expiry during a
business lock wait denies the mutation; the isolated PostgreSQL verifier
holds an approval lifecycle lock and advances the session clock to exercise
that boundary. Trusted worker/service calls and the disposable mock mode
retain their existing behavior. The exact role and username must still
match the initial authorization. Independent security and approved staging
verification remain required.

### Verified continuation checkpoint

#128 at `f1aa988` completed all 17 CommerceOps jobs and autofix
([49080609739](https://github.com/KhangTran69/popify/actions/runs/49080609739));
807 tests, 91.02% coverage. It is prepared for independent review.
Its six fresh-process rounds passed at 32.41 ms acknowledgment p95.
Overload p95 was 40.462 ms acknowledgment, 74.209 s order wait and
40.157 s support wait. Sustained polling measured 7.425 ms/46.599 s/
42.360 s, and sustained dispatch 9.523 ms/0.090 s/1.888 s respectively.
All three workload profiles drained. These are disposable synthetic
observations; the historical 4531.949 ms cause is still unproven.
The observed cold admission/body maximum was 20.703 ms; checkout/replay
maximum was 6.368 ms. No configuration tuning is justified by these
passing samples alone. The refined #132 timing results remain required.

#133's current-revision static run reported formatting of the new cached
state verifier; the exact reported correction is applied and integrated
with the new contradictory-state concurrency exercise, retaining branch
history. #134 and #135 are draft candidates requiring their own CI.
The independent review, approved staging, development-store and sandbox,
receiver custody and staffed response, offsite restore and merchant
acceptance dependencies in the original thirteen entries remain open.
The 85% coverage, 500 ms acknowledgment, 120 s normal queue, 24 h RPO,
4 h RTO and WCAG 2.2 AA requirements and seven decision gates are unchanged.

### Durable reference receiver and phase-level evidence

The optional loopback reference receiver implements the sender's strict
privacy-bounded, immutable receipt contract. It validates authentication,
framing and the exact canonical event, persists before acknowledgement,
refuses conflicting replays and reports storage failures as retryable.
Regression coverage includes concurrent replay, process-level receiver
recreation, authentication and privacy rejection, and the existing real
loopback TLS interrupted-acknowledgment exercise. No actual external
receiver or staffed escalation is established.

#132 at `14f72a4` completed its six-round cold-start job
([49081911000](https://github.com/KhangTran69/popify/actions/runs/49081911000)):
54.088 ms acknowledgment p95, all observations complete. Largest observed
body replay/routing phase 36.700 ms, delivery lookup 5.132 ms, commit
2.710 ms, checkout/lock policy 0.938 ms. These passing phase observations
do not identify the historical 4.53-second cause. Keep the original
threshold and require the remaining workload results; no speculative
tuning or artificial warming is introduced.

### Alert handoff host-loss checkpoint

Capture validates the outbox and associated retry, selected receiver and
delivery evidence under shared locks. Restore verifies the independently
recorded digest and publishes a new isolated private state directory,
preserving immutable event identity, retry deadline and selected receiver.
Synthetic regression simulates an interrupted receipt, receiver mismatch,
restoration and replay to the same durable receipt. It does not restore
old health observations, deploy a receiver, or establish independent
offsite custody. The actual coordinated recovery point, approved encrypted
archive and key custody, verified receiver survival and staffed response
remain required. No original RPO/RTO or acceptance threshold changes.

### December 13 verified acceptance checkpoint

- #129 `9f93861`: [49081003114](https://github.com/KhangTran69/popify/actions/runs/49081003114),
  17/17 CommerceOps jobs plus autofix; 810 tests, 91.04% application coverage.
- #130 `9be0cad`: [49081863511](https://github.com/KhangTran69/popify/actions/runs/49081863511),
  17/17 jobs plus autofix; 813 tests, 91.05% coverage.
- #131 `668d2a7`: [49081874235](https://github.com/KhangTran69/popify/actions/runs/49081874235),
  17/17 jobs plus autofix; 816 tests, 91.11% coverage.

#125–131 are prepared for independent review; review and merge authorization
remain separate. The successful 119/119 jobs are exact-head evidence, not a
claim that subsequent revisions have passed. #132 `14f72a4` passed the
54.088 ms cold-start check, but six regression fixtures retained obsolete
seven-phase timing assumptions. The #133 predecessor inherited those six
failures (812 tests passed, 91.12% coverage); its PostgreSQL cached-record
concurrency exercise passed. Corrected #132 `a8fb3e3` reconciles the fixture
labels, chronology and duration, and validates all refined phase maxima
without relabeling historical seven-phase reports. The fix is integrated
through #133–137. Require exact-revision validation of every newer candidate.

The durable reference receiver and alert handoff checkpoint candidates add
reusable isolated receiver/recovery functionality, not an independently
staffed notification service or a verified operational host-loss exercise.
The original 13 acceptance requirements, seven decision gates, thresholds
and human authorization boundaries remain unchanged. No gate approval,
live integration, actual offsite custody or merchant acceptance is inferred.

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

### Independent pilot error assessment preparation

The offline rubric reviewer receives only the selected preregistered plan
and exact export seal, not active times, original error labels, customer
identifiers or free text. It records one binary assessment per fixed
category/cohort slot, prevents overwrite and omission, and seals the
completed private review to a separately selected digest. The evaluator's
optional independent-review mode checks the unchanged source export,
selected protocol, plan and review digest, reporting matched, incomplete,
disagreement or privacy-suppressed without replacing observations. This
provides a reproducible independent assessment prerequisite, not proof of
reviewer independence, participation, feedback or a gate decision. The
original comparison and reporting minimum are unchanged; actual approved
protocol, reviewer custody and merchant participation remain necessary.

### December 13 validation and operational continuation

#132 at `a8fb3e3` completed 17/17 CommerceOps jobs and autofix
([49083433131](https://github.com/KhangTran69/popify/actions/runs/49083433131)):
822 tests, 91.14% application coverage. It is prepared for independent review.
#125–132 now have 136/136 successful jobs at their recorded heads.
Six fresh-process receipts measured 62.659 ms acknowledgment p95; maximum
body replay/routing 43.857 ms, lookup 6.290 ms and commit 3.818 ms.
Overload measured 10.005 ms acknowledgment, 83.561 s order and 40.953 s
support p95; sustained measured 8.302 ms/48.437 s/49.138 s;
sustained dispatch measured 7.107 ms/0.077 s/1.937 s.
All three profiles drained. The historical 4.53-second failure remains
causally unresolved; no speculative tuning or threshold change.

#133 at `20fc15b` passed 823 tests at 91.14% coverage, static, cold-start
and PostgreSQL checks; its full run [49083460450](https://github.com/KhangTran69/popify/actions/runs/49083460450)
still requires terminal success. Earlier #134 `71ed52f` and #135
`fcd841a` PostgreSQL runs 49082837621 and 49082901034 explicitly passed
the concurrent contradictory-outcome guard and the latter's managed
reviewer session expiry after a business lock. Those revisions failed
the inherited six timing-fixture tests; #135 also failed formatting.
The timing corrections and reported formatting are integrated into newer
heads. Require exact-revision CI, not inherited readiness.

The reference receiver now anchors receipt publication to a directory
descriptor and pins its configured storage identity for the running sink.
Storage substitution or failed file/directory durability cannot acknowledge
the event; retry retains the original bytes and immutable receipt.
The isolated alert restore now holds delivery until separate custody
authorization, rejects mismatched digest/receiver selections and suppresses
historical receipt observations until a fresh matching receipt. The offline
pilot rubric reviewer records and seals timing-blind slot assessments;
its optional required evaluation rejects disagreements or unavailable
evidence without overwriting the source. All these additions need their
own validation. Neither reviewer identity, merchant participation, actual
receiver custody, approved host loss, nor gate approval is inferred.

The original 13 entries, seven gates, 85% coverage, 500 ms acknowledgment,
120 s normal queue wait, 24 h RPO, 4 h RTO and WCAG 2.2 AA remain unchanged.
No merge, deployment, live provider, credential or protected environment
access is authorized by this work.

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

### Paired sender and reference receiver recovery

The optional private receiver inventory now binds canonical final receipt
records to a separately selected receiver identity, requires a verified
digest for fresh isolated restore, and refuses unknown, incomplete or
noncanonical receipt storage. The paired recovery regression recreates
both sender and reference-receiver state from independently selected
snapshots after an interrupted acknowledgment and checks original event
identity, backoff and one immutable receipt. This is local synthetic
preparation only; authorized encrypted custody, actual independent
receiver survival, coordinated recovery point, measured RPO/RTO and
staffed response remain unverified. No original acceptance requirement
or authorization boundary is changed.

### December 15 integration and coordinated reference recovery

#140 `61afd12` retains the merged #139 tree and both exact main dependency
blobs (FastAPI 0.165.2). #141 `6d6fdb4` descends from both and adds sender
custody identity checks. Main `7bed00f` and #139 `f18e2a3` each passed
17/17 CommerceOps jobs plus autofix. At this checkpoint #140 had seven
successful jobs and ten running, including its passing cold-start,
PostgreSQL concurrency and browser checks; #141 CommerceOps was queued.
Neither new candidate is ready until its full exact-revision checks pass.

The coordinated local reference recovery candidate captures sender and receiver
at a shared locked cut, verifies selected binding and matching pending receipts,
rejects inconsistent order or missing surviving acknowledged retry evidence,
and publishes both restored directories together with the sender still held.
Its regression exercises interrupted acknowledgments, concurrent replay,
lock ownership, digest mismatch and interrupted restore publication.
This only applies to a dedicated local reference receiver, not an independently
hosted or approved receiver. Actual independent custody and measured host-loss
recovery remain required. No original acceptance entry or gate is waived.

A durable preparation without a subsequent outcome for the same attempt
cannot be downgraded to a retryable/exhausted execution by mutable row
state alone. The shared contradiction predicate blocks original and related
revision execution and recovery, and existing operational and recovery views
surface the mismatch. The regression and PostgreSQL verifier interrupt a
prepared action, alter its mutable state, and exercise competing workers;
require current-revision CI. An actual provider sandbox remains external.

The durable escalation candidate treats failed receiver binding reads and
failed history publication as unavailable observations before escalation.
This prevents an invalid history from resolving a critical incident and
preserves the separate outbox for a binding-read failure. Require exact-head
regression and operational verification; independent delivery/ownership remain open.

### December 15 verified intermediate results and remaining gates

- #140 at `61afd12` ([49480526602](https://github.com/KhangTran69/popify/actions/runs/49480526602)):
  845 tests, 91.14% application coverage, autofix and 15/17 CommerceOps
  jobs passed at the observed checkpoint. Six fresh starts measured
  36.221 ms acknowledgment p95; overload measured 9.415 ms acknowledgment,
  76.634 s order and 40.690 s support queue p95; mixed measured 55.835 ms,
  58.988 s and 62.300 s respectively. Sustained profiles remained running.
- #141 at `6d6fdb4` ([49480676131](https://github.com/KhangTran69/popify/actions/runs/49480676131)):
  847 tests, 91.14% application coverage, autofix and 9/17 jobs passed at
  the observed checkpoint. Six fresh starts measured 38.790 ms p95.
  PostgreSQL concurrency, browser, PITR and static checks passed.
- #142 initial `3574b9f` ([49481045051](https://github.com/KhangTran69/popify/actions/runs/49481045051)):
  850 tests, 91.14% coverage. Static formatting failed in two files;
  the reported formatting diff was applied at `d04fa81` and carried
  into the #143 and #144 dependency histories. New heads require new CI.
- #143 adds the unmatched committed preparation guard and concurrent
  original/replacement worker verifier; #144 adds durable escalation
  on unavailable receiver/history inputs. These remain draft candidates.

Current main `7bed00f` remains an ancestor of the combined candidate.
The candidate descends from the #139 intermediate merge and #141 custody
change, without reverting the main dependency update. Passing synthetic
cold-start observations and the mixed/overload profiles do not establish
the cause of the historical 4.53-second sample. Retain that failed
observation and the existing latency limit; require sustained outcomes.

All original acceptance entries remain controlling. The current evidence
strengthens code review preparation (combined tree and CI), workflow
correctness (interrupted preparation, replacement and duplicate prevention),
operational health (durable incident continuity), capacity (measured synthetic
profiles), and backup/recovery (coordinated local reference recovery).
Identity and ingress still require independent security review and approved
deployed verification. Privacy still requires approved retention and processing
policy. Accessibility still requires independent manual WCAG 2.2 AA review.
Shopify and provider execution still require separately authorized development
store and sandbox acceptance. Merchant validation still requires actual approved
participation, comparable workload and independent measurement. Multi-store
and commercialization still require demand, tenant isolation, cost and legal
decisions. No acceptance row is declared satisfied externally.

The seven formal gates remain open: M1 owner assignments and formal baseline
decision; M3 independent security review and approved recovery evidence; M6
approved private HTTPS staging, rollback, representative load, manual
accessibility and development-store exercise; M9 authorized controlled
merchant participation and privacy approval; M12 observed value and approved
commercial decision; M15 real stability/expansion evidence; M18 sustainable
assigned ownership and maintenance. Actual independent encrypted custody,
key access, receiver ownership and measured operational RPO/RTO remain separate
prerequisites. No merge, deployment, live action, or external gate approval
is inferred.


### Cold-start and workload evidence continuation

The fresh-process drill now records client connect/send, header wait and body
read separately, validates their sum and the complete server phase record,
and retains client/server differences without attributing them to a single
cause. The original six starts and 500 ms p95 limit are unchanged. Refined
workload manifests also verify actual worker completion and zero failed,
exhausted, duplicate or deferred worker outcomes; legacy seven-phase reports
retain their historical validation contract. The historical 4531.949 ms
sample remains unresolved. Require exact-revision CI for these changes;
no operational acceptance or decision gate is advanced.


### Pilot evidence custody continuation

Final export and independent timing-blind rubric seals recheck selected
inputs, source state and exact reviewed bytes before publication. The
selected destination directory identity must remain unchanged. Synthetic
regressions substitute a selected export digest, review bytes or finalized
export during sealing and require refusal without a published seal.
This protects measurement preparation for M9/M12; actual merchant
participation, independent assessment, approved privacy and measured
business value remain open. Require current-revision regression results.


### Coordinated recovery interruption continuation

A bound retry whose event has already left the sender queue now requires
both a surviving receiver receipt and the in-flight retry plus bound
delivery state that the relay persists before acknowledgement. A missing
delivery observation or a temporary/blocked retry cannot masquerade as
interrupted acknowledgement cleanup. Standalone receiver checkpoint
publication also rechecks selected destination directory custody before
staging or cleanup. Regression exercises cover actual interrupted retry
cleanup and destination substitution. Require exact-revision recovery
and regression results; independent offsite custody and operational
RPO/RTO remain unverified.


### Reconciliation history reverse-integrity continuation

The shared history predicate now also requires every reconciliation audit
event to have a corresponding assertion for the same approval, execution
and revision. Removing a newer dispute cannot restore an older confirmed
nonexecution claim or authorize a replacement action. Regression and
PostgreSQL concurrency exercises retain both audit events, remove the
newer assertion and require zero adapter invocations. This is synthetic
fault injection in disposable fixtures only; no historical records are
modified in an operational environment. Require exact-revision CI and
independent review. The 13 original entries and seven gates remain open
where externally required.


### Concurrent watchdog observation continuation

The independent scheduler now serializes observation, history and durable
incident publication using a dedicated nonblocking watchdog lock for the
selected escalation outbox. Concurrent observers cannot publish an older
healthy result after a newer failure. Lock contention returns unavailable
without changing incident state; the lock path is also protected from
history/input aliasing. Regression checks cover lock ownership at both
boundaries and preservation of an active incident during contention.
Require exact-revision CI; externally owned notification and scheduler
acceptance remain separate.


### Integrated action contract and recovery continuation

The shared outcome guard now binds retryable/exhausted attempt results
to the prepared action and evidence hash as well as the attempt number.
Recorded reconciliation also independently prevents a downgrade of the
original ambiguous execution, even if the original outcome audit is
missing. Disposable fault-injection regressions and competing PostgreSQL
workers exercise the guards without invoking another adapter.

Prior exact-revision evidence: #140 and #141 completed 17/17 CommerceOps
jobs each; #141 had 847 passing tests and 91.14% application coverage.
#142 unit verification reported 850 passing tests; its full validation
remains separate. Six-start acknowledgment p95 measurements for #142 and
#143 were 37.584 ms and 48.590 ms respectively. The historical 4531.949 ms
excursion remains causally unresolved. All new changes require their own
exact-revision results; no release gate or external acceptance is closed.

The #145 private-staging managed browser job failed at the account-change
confirmation focus assertion (job 152328537799). The same-URL redirect
previously used a URL-only wait, which can resolve on the old document.
The combined verifier now waits for the actual navigation/load before
asserting the same focus behavior, retaining the reload/non-replay and
stale-account checks. Require a passing combined private-staging job before
claiming correction; no manual accessibility acceptance is implied.


### Durable pre-invocation ownership continuation

The worker now records the exact preparation audit identity before
committing, and verifies that the same action/evidence/attempt has exactly
one preparation and no outcome under the reacquired lifecycle/source
locks before calling an adapter. Missing, replaced, duplicated or already
completed preparation evidence quarantines the attempt. Disposable
SQLite and PostgreSQL fault-injection checks exercise the commit-to-lock
boundary and competing replacement workers with zero new invocations.
No historical record is changed outside these fixtures; no live provider
is enabled. #143 unit verification reported 852 tests and 91.15%
application coverage, prior evidence only. Require exact combined CI.


### Paired recovery authorization continuation

Paired restore now creates a versioned sender hold bound to the selected
pair digest. The standalone sender release cannot authorize that hold.
The coordinated resume command requires explicit approved custody and
rechecks the exact restored sender state and receiver receipt inventory
under both publication locks before releasing the hold. Synthetic
regressions cover changed sender and receiver state, standalone release
refusal and successful coordinated replay. This implements the offline
local recovery path only: actual offsite custody, independently staffed
receiver, host-loss RPO/RTO and operational authorization remain open.
#142 exact revision d04fa81 completed 17/17 CommerceOps jobs and autofix
with 850 tests and 91.14% coverage, and was marked ready for review.


### Managed maintenance continuation

The trusted maintenance workflow now atomically records a bounded login
pause and revokes existing operator sessions, serialized with all
PostgreSQL login/account operations. Dry-run is the default; applying
pause or early release requires explicit approval confirmation. The
append-only maintenance decision is shared across processes and survives
restart; malformed decisions block new login. Disposable tests exercise
session invalidation, login denial, expiry, early release, preservation
of accounts and failure budgets, and competing PostgreSQL login attempts.
No actual account, deployment or external acceptance is affected.


### Managed maintenance operational verification

The maintenance state is now included in the aggregate private operational
snapshot, metrics and read-only status page. The durable alert monitor
records the pause and invalid-decision incident, preserves an open pause
when evidence becomes unavailable, and observes an approved release.
Regression exercises include the transition sequence and content-free
observations. This is technical operational preparation, not an approved
maintenance event or actual staffed escalation.

Exact prior revision #143 a098550 completed all 17 CommerceOps jobs and
autofix (run 49481565187), with 852 tests and 91.15% coverage. Sustained
polling acknowledgment/order/support p95 27.615 ms/45.584 s/51.049 s;
sustained dispatch 8.367 ms/0.091 s/0.145 s. Both drained, no failed,
exhausted, duplicate or deferred worker outcomes. Marked ready for review.
The corrected mandatory browser focus assertion passed private staging at
15f2839 (job 152333487262); later exact revisions must pass separately.
#144 six-start p95 49.995 ms, still non-recurrence rather than causal
resolution. Expanded #145 client observations remain pending.


### Shopify partial receipt continuation

The order update path preserves omitted business facts rather than applying
initial-insertion defaults to newer sparse receipts. Explicit null email
still clears the saved email, and stale receipts cannot restore it.
The exact latest minimized payload is retained separately, not synthesized
from accumulated facts. Signed HTTP regression and competing PostgreSQL
worker exercises cover this behavior, including replay and source ordering.
This does not authorize provider credentials or a real merchant store.


### Historical data lifecycle review

The authorized read-only privacy inventory now optionally checks saved
delivery and order payload shapes against the current minimization
contract. It reports bounded aggregate categories, including excluded
legacy fields and invalid stored shapes, without exposing identifiers or
rewriting records. Refuses incomplete or oversized scans. Disposable
regressions verify counts, non-disclosure, preservation and no partial
result on bound failure. Approved retention/deletion policy, legal
review, and actual merchant data authorization remain outstanding.


### Cold receipt phase attribution continuation

The completed expanded #145 cold-receipt job 152328537805 recorded six
verified fresh-process receipts, p95 53.013 ms, client-minus-server
differences 1.313–3.013 ms, largest client header wait 51.631 ms and
largest server body replay/routing phase 34.592 ms. This is additional
non-recurrence, not a causal finding about the historical 4531.949 ms
excursion. The most prominent remaining server aggregation is now split
at first buffered-body replay, distinguishing buffer-to-replay from
replay-to-ready. No extra I/O, warm-up, acceptance threshold, workload
profile or sensitive timing label is added. The collector requires the
current complete schema; the independent artifact verifier retains
historical 7- and 13-phase schemas and their respective checks.
Require exact-revision validation of this diagnostic change.


### Newly observed cold-start breach

The #146 expanded cold job 152329107966 failed at 724.181 ms p95.
Round four had 722 ms server duration, including 685.031 ms in the
combined audit-flush/commit interval. The client/server difference was
2.181 ms. All six receipts were verified; this is a real breach, not
invalid evidence or a network-only delay. The underlying commit delay
and whether it relates to the original 4531.949 ms event remain unknown.

The signed receipt now explicitly flushes the audit inside the existing
transaction before the durable commit and measures those intervals
separately. No receipt is acknowledged before commit. The disposable
cold-only database overlay enables slow-statement timing (100 ms,
no parameter logging) and WAL I/O timing; the drill reports only
fixed SQL categories and cumulative WAL observations around the measured
receipt. Counters may lag or include other cluster activity, and do not
alone prove causation. This is diagnostic instrumentation, not a claim
of a latency fix. Synchronous durability and the 500 ms gate remain
unchanged. Historical 7-, 13-, and 14-phase artifact schemas remain
independently verifiable without relabeling their evidence.


Database baselines are taken before each API recreation, not after
readiness, to avoid inserting an extra observation delay before the
measured first request. The WAL/log window can include process startup
and database activity, so cluster counters are contextual rather than
request-attributed. The isolated timing overlay itself is instrumented
and must not be confused with an uninstrumented deployed measurement.

#144 exact revision 1a68158 completed 17/17 CommerceOps jobs and
autofix (49481956417), 857 tests and 91.15% coverage. Sustained polling
ack/order/support p95 10.322 ms/50.408 s/45.846 s; sustained dispatch
14.694 ms/0.106 s/0.133 s. Both drained without failed, exhausted,
duplicate or deferred worker outcomes. Marked review ready.
#145 unit job 152328537833 reported 863 passing tests and 91.15%
coverage; its original private-staging failure remains in its own
history. The corrected browser journey passed again at ead4da6
(job 152338722344). No combined full-CI or independent review
completion is inferred.

### Explicit late-order matching continuation

An authorized reviewer can confirm a newly available unique selected-store
order for a previously unlinked pending reply. The observation is bound to
the candidate facts, rechecked under lifecycle/source locks, and creates a
fresh pending revision preserving prior evidence. Signed partial update,
stale confirmation, replay, subsequent separate decision and mock execution
are exercised through HTTP; competing PostgreSQL requests require one
replacement and no execution. Existing linked records are never silently
reassigned. Require exact-revision validation; no live merchant activity.


### Subsequent verified evidence and open defects

#145 original revision completed 16/17 CommerceOps jobs (the already
corrected private-staging focus failure remains in its own history).
#146 original revision completed 16/17; its cold-start failure remains
open. Unit jobs #146, #147 and #148 reported respectively 866 / 91.15%,
868 / 91.15%, and 869 / 91.16%. The #147 and #148 six-start p95 results
were 156.135 ms and 38.978 ms; #147's largest combined audit/commit
interval was 117.269 ms. These are non-recurrence, not resolution.
#148 static job 152331329648 identified the exact unformatted assertion
in tests/test_workflow_recovery.py. Applied the reported Ruff formatting
diff in the consolidated candidate, preserving the assertion. The
instrumented cold run at dd3351c remains queued; its private staging
passed. No new durability, latency, or external acceptance claim.

The private-staging browser verifier now also seeds a disposable late
order after triage, checks support cannot see the confirmation control,
exercises the reviewer keyboard confirmation and scans the new review
screens for detected WCAG A/AA violations and reflow. The independent
post-browser database check requires two revisions, exactly one attributed
link event and zero execution rows for the linked case. The existing
staging browser focus correction and approved/rejected action checks
remain unchanged. Managed HTTP negative tests reject support and auditor
refresh submissions before mutation. These are unvalidated additions
until exact-head CI completes.


### December 17 integration and restored custody checkpoint

Main `1ffb6793` contains the merged #140 tree; its tree is identical to
#140 `61afd120`, the merge base of the previously combined head. #141–144
are merged into their intermediate branches and their contributions are
already retained by the consolidated candidate. Their recorded 85/85
CommerceOps jobs remain successful; #147 `de21f8c` also passed 17/17.
#145 and #146 retain the original private-staging and cold-start failures,
respectively; #148 retained its formatting failure. No historical evidence
or independent review is replaced.

- Combined `dd3351c`, [49487233970](https://github.com/KhangTran69/popify/actions/runs/49487233970):
  16/17 jobs; cold p95 35.339 ms and static formatting failure.
- Combined `60dc9f6`, [49489070685](https://github.com/KhangTran69/popify/actions/runs/49489070685):
  16/17 CommerceOps jobs plus autofix; 891 tests, 91.24% application coverage.
  PostgreSQL concurrency, PITR, all scheduled workloads, private staging
  and browser accessibility passed. The late-order confirmation journey
  and existing saved/stale-account focus checks passed, with zero detected
  axe violations in the reported journeys. Ruff reported eight unformatted
  files; the exact formatting changes preserve the Python syntax trees.
- Six instrumented cold receipts at `60dc9f6` measured 53.446 ms p95,
  with maximum audit flush 2.148 ms and commit 0.474 ms. At `dd3351c`
  maxima were 1.938 ms and 0.432 ms. Neither result establishes the cause
  of the prior 724.181 or 4531.949 ms excursions. No latency or durability
  requirement is relaxed.

The sender capture path now checks the durable restore hold under the
relay, hold and outbox locks. Unreleased, malformed or receiver-inconsistent
holds refuse capture, including coordinated capture and publication. The
original independently selected checkpoint must be retained until custody
release; recapture after approved release preserves the retry state.
The disposable regression exercises original-state refusal, paired and
standalone release, malformed and changed holds, and no publication on
refusal. Full CI is required at the resulting combined revision.

A separately opened dependency update (#150) failed installation because
its new project pins did not match its existing lockfiles. It remains
separate from the validated roadmap dependency baseline until its own
resolution and integration checks pass. All 13 original acceptance entries
and seven formal decision gates remain open where their required external
or independent evidence is missing. No merge, deployment, external custody,
protected environment or real merchant activity is authorized by this change.
