# Single-store release acceptance gates

PoPify is mock-only. These gates distinguish repository verification from a real operational release. Record evidence URLs and exact commit before marking a gate satisfied; never treat a CI fixture as customer validation.

| Gate | Required evidence |
| --- | --- |
| Code review | All exact-head CI jobs green, independent security/code review, no unresolved critical issue; review migrations and configuration changes |
| Identity | Managed PostgreSQL accounts, deny unauthorized mutations, verified revocation and protected private HTTPS access; MFA/SSO where required; documented break-glass ownership |
| Ingress | Separate public signed-intake and private operator boundaries; trusted certificates/proxy configuration; tune per-IP/global request limits from approved traffic |
| Workflow correctness | Signed intake persisted before acknowledgment; duplicates/out-of-order events, competing workers, human approval, uncertain outcomes and due retries verified; no unintended successful execution in regression suite |
| Operational health | Alert transitions and external delivery/recovery verified; on-call ownership; liveness/readiness and sustained worker health observed |
| Capacity | Representative sustained workload with p95 webhook acknowledgment <=500 ms and normal queue waiting <=120 s; document arrival rate, scheduler interval, queue depth, failure rate and environment. Low-rate synthetic CI is not sufficient |
| Backup/recovery | Encrypted backups, independent key recovery, offsite transfer, PostgreSQL and n8n state restore, tested RPO <=24 h and RTO <=4 h under approved deployment |
| Privacy | Approved inventory, access/retention/deletion and incident procedures; no real customer data before approval. AI processing requires separate documented review |
| Accessibility | Automated scans and manual keyboard, screen reader, zoom, contrast and managed-role journeys against staging; WCAG 2.2 AA target, not a certification |
| Shopify integration | Authorized development store, actual signature, retries, replay/out-of-order and field validation; no real orders or customer information |
| Provider execution | Provider-specific sandbox, idempotency and reconciliation evidence, separate authorization; live financial/customer actions remain disabled |
| Merchant validation | Approved single-store mock/read-only pilot, baseline and observed handling time/errors, agreed goals (proposed >=20% median handling-time reduction); no invented results |
| Multi-store/commercialization | Verified tenant isolation, demonstrated buyer demand, commercial/legal approval and separate authorization |

## Maintenance cadence

Review CI failures and dependency updates before merging. Monthly: review queue trends, alert noise, access, secrets, retention and dependencies; record owners for open risks. Quarterly: rehearse restoration, manual accessibility and representative queue capacity in an isolated environment. Before each deployment: back up, verify migrations and rollback/restore instructions, test with mock-only settings, and preserve human approval history. Deployment, merchant pilot, live provider actions and commercial commitments are not authorized by repository tests.

The repository CI now includes an encrypted n8n state recovery drill on a separate volume. Record its result and measured duration alongside PostgreSQL restoration evidence; host-loss recovery, independent key recovery, actual RPO/RTO and offsite storage remain distinct gates.

The local alert outbox preserves unacknowledged events and supports explicit acknowledgement; actual relay delivery, deduplication and escalation ownership must be exercised on the approved host before deployment.

Use [OPERATIONAL_HANDOVER.md](OPERATIONAL_HANDOVER.md) to record ownership and evidence, run incident procedures and preserve rollback boundaries. A CI-green branch is necessary but not sufficient for a real deployment.

CI exercises a fresh synthetic recovery keyring and rejects truncated encrypted archives before restoration. This does not establish actual offsite custody or authenticity of an archive obtained from an untrusted source; validate provenance separately before an authorized restore.

Expired authentication-artifact cleanup is implemented with a dry-run default and explicit apply flag. Business-data deletion remains blocked on an approved retention policy and evidence-preservation review.

Agree a human-review escalation threshold with the designated operator before pilot access; CI defaults to 24 hours and verifies overdue-review and unresolved-execution alerts without exposing record identifiers. Alert delivery and staffing remain operational gates.

The scheduled CI workload also includes a mixed synthetic profile: 12 orders every 15 seconds, their dependent support inquiries, and 24 independent damaged-item inquiries every 8 seconds. It measures separate paired and independent support waits, acknowledgement times and combined backlog/drainage. Its acceptance requires backlog growth, bounded drain within 660 seconds, preserved unmatched-order privacy, stable request-key replay, conflicting replay rejection and pending human approval without execution. This is a provisional synthetic overload regression, not a production capacity or support SLA.

The local reference alert relay verifies a durable receipt before acknowledgement, including replay after interruption between receipt and acknowledgement. This validates local handoff semantics; an actual external alert destination and staffed escalation path remain release gates.

The measured 48-item mixed workload at 0316dd7 drained all work but peaked at 21 support cases with support p95 226.038s (run 46048976747). The extra mock-only poll at second 30 of each minute keeps the regular minute poll and five-item transaction bound, while raising nominal mock support capacity from five to ten per minute. The API disables the extra poll before touching work in non-mock mode. The mixed regression now requires support p95 <=180s, and an 84-item sustained synthetic profile (24 orders every 20s, 24 paired inquiries, 36 independent inquiries every 15s) requires both order/support p95 <=120s and full drainage within 900s. These are proposed test thresholds, not observed new results or merchant SLAs. A smaller backlog is success, not a reason to fail the mixed test.

The encrypted custody-copy implementation requires a distinct mounted filesystem outside disposable CI, immutable no-clobber publication, independently recorded ciphertext digest and a matching GPG recovery key. The synthetic drill removes its original ciphertext and restores from the verified copy. Actual independent-site access controls, remote immutability, key-custodian exercise, PITR and operational host-loss RPO/RTO still require approved infrastructure and measured recovery evidence. Receipt-age inventory is read-only; deletion remains gated by retention policy.

A dedicated isolated PostgreSQL 16 physical backup/WAL recovery job is added as a repository PITR acceptance check. Require its actual successful result at the reviewed revision before claiming repository-level PITR capability. A passing named-restore-point exercise after simulated volume loss still does not satisfy operational continuous WAL archiving, real offsite retention, actual host-loss RPO/RTO, or deployment authorization.

Continuous encrypted WAL custody candidate: require the new disposable real-archiver failure/recovery step to pass. Production activation requires a verified independent mounted destination per cluster, archive freshness and disk alerts, recovery-key inventory, complete timeline/base/WAL-chain catalog and measured host-loss recovery. Existing archive entries must remain immutable during rotation and retention review.

Custodian lifecycle tooling adds explicit redundant-copy pruning with dry-run default, independent verified retained ciphertext, approved receipt-age threshold and interrupted-cleanup handling; it does not decide or automate business retention or WAL-chain removal. Streamed GPG rotation keeps the original recovery set and requires separate recovery verification and custody authorization before key retirement.

The integrated physical recovery set candidate requires successful exact-head CI showing encrypted continuous WAL plus a separately encrypted verified base, complete same-timeline catalog, missing/corrupt segment rejection, independent-key restore after disposable source loss and application/authentication checks. The selected target age is not an operational RPO. No automated chain or key retirement is authorized; multi-timeline recovery and independent offsite custody remain release gates.

The optional independent recovery-health check and WAL archiver monitor must pass through the durable alert outbox and approved receiver before pilot. Validate stale/missing receipt detection, chain verification failures, independent copy failures, rehearsal evidence and archive failures; no recovery health receipt is independent proof of key usability. Component-level pruning of physical recovery sets is prohibited.

Version 2 recovery catalogs require explicit descendant timeline and complete validated PostgreSQL history ancestry; version 1 remains supported. A real promoted-branch drill is required before accepting descendant recovery. Multi-range base backups remain unsupported.

Recovery dependency planning is read-only and explicitly inventory-scoped; it never authorizes key retirement or shared WAL deletion. Reversible whole-set quarantine requires independent verified survival and approval; permanent deletion is not implemented. Verify registered and unregistered dependencies, actual recovery and key custody before any irreversible external action.

Complete recovery-set rotation is an additive custodian operation. Require independent verification of the new catalog digest, new-key decryption and a successful recovery rehearsal before adoption; preserve the original chain and keys. No automatic or permanent key retirement is implemented.

Post-promotion version 3 base recovery and replacement-only full-set restoration require passing exact-head CI. A backup captured across a promotion is refused and must be replaced by a stable post-promotion capture; original production keys and sets remain preserved until separately approved lifecycle decisions.

The rotated n8n archive exercise requires successful actual scheduled processing after replacement-key-only restore, verified stopped-volume integrity and synthetic source loss. Production configuration and the n8n application encryption key require independent custody; backup key rotation does not change application encryption keys.

Independent replacement-key usability evidence now includes actual decrypt-all verification, not fingerprint presence; test public-only failure and durable alert handling. Recovery keys must remain on the independent custodian, and new-key decryption alone cannot authorize retirement or deployment.

The coordinated full-stack rehearsal requires actual exact-head live Compose success with physical PostgreSQL PITR, matching encrypted n8n/configuration, replacement-only key, source loss, authentication revocation before network reconnection, and actual scheduled recovery. No external provider or production environment is exercised.

A PostgreSQL standby promoted during pg_basebackup cannot be treated as a valid spanning capture. Use the bounded stable-primary restart coordinator and verify actual promotion-boundary retry in disposable CI before adoption. Do not claim arbitrary spanning backup support.

A full-stack generation requires a separately held digest of its immutable three-component catalog and successful all-component verification before restoration; no missing component may be silently replaced from another generation.

The disposable managed-identity verifier now reports an explicit five-inquiry synthetic support cohort with successful, rejected, retried, reconciled and interrupted outcomes. The aggregate report uses persisted event timestamps and execution records, counts incomplete or inconsistent outcomes separately, and never exports messages, customers, identifiers, actors or evidence text. Queue-to-draft, request-to-decision and queue-to-mock-success are elapsed workflow durations, not active human handling time. Actual baseline and observed human handling time, errors, customer feedback and the merchant-approved comparison remain external pilot requirements; the synthetic report cannot establish the proposed 20% business-value target.

The disposable pilot verifier also reports explicitly selected initial signed order receipts, verifies the persisted order linkage and chronology, and shares the approval outcome classifier with support. It measures intake-to-processing, intake-to-review-request, request-to-decision and intake-to-mock-success separately. Missing or contradictory receipt linkage is excluded from successful outcomes; duplicate delivery is not a second order. The PostgreSQL exercise includes a later signed update, stale replay, stale approval rejection, fresh decision and one mock execution without changing the real order fulfillment state. These measurements are not merchant handling time or operational SLA evidence.

Synthetic order cohort reporting counts unprocessed and inconsistent selected receipts in its overall outcome denominator instead of silently excluding them. A clean mock outcome additionally requires the persisted execution action, evidence hash and attempt to match both the reviewed snapshot and the success audit; contradictory or unattributed decision events are excluded from clean outcomes and timing samples. The managed verifier includes four explicit order receipts with successful, rejected, uncertain and pending outcomes, alongside the established five-inquiry support recovery cohort. These are small deterministic regression cohorts, not representative merchant workloads or a handling-time baseline.

For a reconciled predecessor, cohort reporting requires the complete ordered reconciliation chain and exactly one matching audit per assertion, including actor, outcome, previous revision, execution identity and correlation. Missing or contradictory reconciliation evidence cannot turn a replacement action into a clean success; the disposable PostgreSQL verifier removes one audit in a rolled-back transaction and checks both exclusion and restored attribution. A concurrent managed administrator HTTP exercise verifies that only one role change can commit for the same observed account history version.

### Active handling-time and error comparison

The offline `python -m scripts.pilot_value <local-aggregate.json>` command prepares descriptive M9/M12 evidence without accessing the application database or external services. Its input accepts only two anonymized cohorts, with the total cases, measured active handling durations in seconds (one per measured case), count assessed against the agreed error rubric, and number of assessed cases with errors. It reports measurement coverage, medians, error rates, relative median reduction, and percentage-point error-rate change. It refuses unknown fields and suppresses comparative claims when either cohort is empty or incomplete. The optional comparison target must be supplied explicitly; the original proposed 20% target is not an approved commitment. Example for a disposable synthetic demonstration:

```json
{
  "scope": "synthetic",
  "target_percent": 20,
  "baseline": {
    "total_cases": 3,
    "active_handling_seconds": [80, 100, 120],
    "cases_assessed_for_errors": 3,
    "cases_with_errors": 1
  },
  "observed": {
    "total_cases": 3,
    "active_handling_seconds": [60, 75, 90],
    "cases_assessed_for_errors": 3,
    "cases_with_errors": 0
  }
}
```

Use synthetic inputs until a separately authorized pilot establishes the measurement method, comparable workloads, active-time baseline, error rubric and data handling rules. `operator_supplied` labels a future anonymous aggregate input; it does not prove authorization or representativeness. Do not include participant, customer, merchant or case identifiers, raw messages, feedback text, or elapsed queue durations. No synthetic comparison proves actual business value or constitutes a continue/defer/cancel decision.

For `operator_supplied` evidence, the input must also contain an explicitly selected `minimum_reportable_cases` integer of at least two, agreed under the approved privacy procedure. This is a disclosure control, not a pilot acceptance threshold. If total cases, measured durations or assessed cases fall below that minimum, the calculator suppresses that cohort's numeric results and any comparison. If either binary error cell (errors or nonerrors) is smaller than the minimum, it suppresses the error count, rate and comparative rate change while preserving an otherwise eligible handling-time comparison. Synthetic fixtures retain their original reporting behavior. Keep inputs and outputs local to the approved operator: exact medians and overlapping cohorts can still reveal information, so this suppression rule is not an anonymization guarantee or permission to publish reports. The privacy owner must approve cohort selection, repeated reporting, access and retention before any real evidence is collected or shared.

The combined restricted-runtime and dependency candidate must verify both legacy and opt-in startup paths, the actual managed HTTP lifecycle under the restricted login, migration-owner and excessive-grant rejection, locked dependency installation/audit, and the unchanged workload and encrypted recovery checks. This is repository-level evidence only; approval of actual split-role staging, credential custody and formal decision gates remains separate.

The independent scheduler watchdog distinguishes successful idle relay runs from missing or stale monitor/relay completion receipts, even if the outbox is empty. Its exit 2 requires a separately owned escalation path. Verify the actual scheduler, independent receiver and failure detection on the approved host; a local receipt is not external delivery evidence. The synthetic full-stack objective report measures verified PostgreSQL restore-point age and loss-to-verified-service duration against the existing limits, without satisfying operational RPO/RTO or authorizing release.

The optional identifier-free arrival-plan exercise accepts only ordered synthetic arrival offsets and a bounded drain deadline, uses the same real HTTP and scheduled worker verifier, and applies the original normal queue and acknowledgement limits. Existing fixed profile criteria remain unchanged. Automated browser reflow at 320 CSS pixels is an additional regression check, not a replacement for manual zoom, text-resize and assistive-technology testing. See [pilot readiness](PILOT_READINESS.md) for the outstanding external evidence and decision materials.

Keyed audit checkpoint verification detects missing or changed previously captured audit rows using a bounded read-only PostgreSQL snapshot and independently held authenticated checkpoint. The disposable migration verifier exercises an out-of-sequence commit and owner alteration of one synthetic row. Review separately approved external custody, key management, scope, completeness and retention; this is not proof of immutable off-host logging, approval, or nonrepudiation.

Audit comparison health can now feed the existing durable monitor and relay, preserving a known integrity failure through missing/unavailable observations. Pilot value reports also suppress a cohort with a small nonzero unmeasured or unassessed remainder, so totals and coverage cannot disclose it by subtraction. Independent custody, privacy review and operational evidence remain required.

Optional required recovery-evidence monitoring now identifies omitted key verification and missing or stale catalog-bound PostgreSQL point witnesses. The original 24-hour RPO and 4-hour RTO remain unchanged. The disposable recovery exercise emits a synthetic witness from its already verified recovery marker; independent operator-supplied witness provenance and complete deployed recovery evidence remain outstanding.

The offline operating-cost and maintenance-capacity assessment provides M15/M18 decision inputs without guessing expenses, labor, availability or budget. It distinguishes estimates from operator-supplied observations and requires complete same-period categories before calculating a balance. It does not establish sustainable operation or add an acceptance threshold. The pilot-readiness document includes concrete independent security, manual accessibility, representative workload, pilot measurement and ownership review procedures.

The private mock staging configuration explicitly rejects incompatible runtime settings at startup. Restricted readiness and the optional durable grant-monitor probe now verify the live grant contract after startup; the disposable PostgreSQL verifier demonstrates drift and restored readiness, without repairing grants or modifying production configuration. Actual deployed privilege review, admission/traffic handling, independent alerts and security acceptance remain separate.

The optional measured rehearsal requirement binds actual loss-to-verified-service and last verified PostgreSQL point chronology to the exact catalog, tests the original RPO/RTO thresholds and refuses ordinary acceptance of synthetic evidence. The disposable full-stack rehearsal records its observed chronology after service verification. A real host-loss rehearsal, independently verified coverage and operator review remain required; no decision gate is approved by this check.

Scheduled workload evidence now records observed arrival-start timing relative to intended synthetic arrivals, and refuses invalid negative or nonfinite latency measurements. All existing normal, overload and mixed performance thresholds are unchanged. Narrow-screen reflow checks record layout separately and run the existing axe checks at 320 CSS pixels, including managed administrator and authorization-error journeys. Synthetic automated evidence is not representative deployed workload or manual WCAG review.

Bounded private watchdog observation history supports M15/M18 operational stability evidence. Missing elapsed slots remain unobserved; later healthy polls do not erase failures in the same slot. This records sampled watchdog state, not continuous service availability, and imposes no new release threshold.

PostgreSQL recovery health supports the same measured chronology requirement as full-stack health; the disposable exact-generation PITR and replacement-key drills use observed point/loss/completion times. Ordinary required checks reject synthetic or legacy scope. Actual approved source-loss and service recovery evidence remain separate, with unchanged 24-hour RPO and four-hour RTO limits.

Optional verified-delivery observations distinguish an idle relay heartbeat from a completed receipt. The watchdog can require a recent observation of the selected local/HTTPS delivery kind without sending probe alerts. Loopback TLS validation remains synthetic; actual approved receiver identity, durable acceptance, independent escalation and staffed response require separate evidence.

Audit comparisons can additionally require a separately supplied authenticated checkpoint anchor. Legacy pass receipts cannot clear a required anchored verification incident; mismatches are unavailable observations. Actual independently selected immutable baseline custody, access controls and independent review remain required.

Queue timing metrics no longer treat invalid negative/nonfinite samples as instant work. The private data-quality alert identifies discarded observations, and the existing normal-queue objective uses the exact 120-second cumulative bucket (95% of measured waits), excluding unrelated scrape targets. The synthetic and operational thresholds are unchanged. Worker failure logs omit caller-controlled identifiers while preserving durable business evidence.

Comparable pilot-value preparation can require fixed disjoint work strata, complete evidence and matching proportional mix before pooled comparative results are reported; privacy suppression applies before comparative release. The aggregate workload input compiles bounded, reportable counts into disposable synthetic arrivals and preserves the established burst profile. Neither proves actual merchant comparability or representative deployed capacity. The original 500 ms, 120-second and overload/mixed acceptance requirements and proposed 20% improvement remain unchanged.

Recovery health output is refused when it overlaps protected generation directories, a recovery keyring, input rehearsal/point witness or lifecycle lock. Browser verification also exercises keyboard focus visibility and navigation at short desktop height and selected managed/mobile focus transitions. Manual WCAG 2.2 AA review and deployed recovery evidence remain required.

The scheduled workload matrix additionally exercises bounded concurrent synthetic arrivals using the existing burst plan. The serial burst, steady, overload, mixed, sustained and dispatch profiles remain present and unchanged in acceptance criteria. The concurrent profile records actual observed arrival task overlap and paired scheduling delays while retaining the original 500 ms acknowledgment and normal 120-second queue objectives; no new deployed performance target is imposed.

Optional delivery evidence can be bound to the exact normalized HTTPS receiver endpoint using a separate private key; a receiver change or legacy unbound observation cannot satisfy the configured required check. Synthetic loopback exercises do not establish actual receiver approval or staffed escalation.

The offline aggregate evidence tools require bounded stable regular-file input and private owner-only custody for operator-supplied evidence. Required comparable-mix evaluation exits nonzero for incomplete, different or suppressed strata while keeping aggregate output privacy-safe. No real evidence, approval, performance threshold or custody assertion is inferred.

The operator reconciliation form supports accessible field correction without losing valid unsubmitted explanation/reference values, unless the observed saved assertion has changed. Invalid or stale correction submissions do not append evidence or execute an action. Automated browser and regression checks do not replace independent manual accessibility or operational acceptance.

A separate duplicate-bursty scheduled profile exercises simultaneous identical intake and replay requests with bounded concurrency, preserving the existing seven profiles. It verifies stable receipt identity, scheduled drainage, unique evidence and no unapproved execution. New order acknowledgments retain the original 500 ms p95 limit; duplicate timing is separately descriptive. The original normal-queue and overload/mixed criteria are unchanged.

Admission-capacity failures are measured separately from accepted webhook timing and have a private diagnostic alert. Operator HTML rejection and routing-error pages remain accessible and contain no submitted content. Invalid queue search text is rejected before database querying. Existing request bounds and all business acceptance thresholds remain unchanged.

A relative-interval pilot-value input can derive active handling durations while excluding waiting and gaps. The comparison requires supplied matching measurement and error-rubric revisions, disjoint work strata, complete coverage and existing privacy controls; it does not establish that the supplied observations are authentic or independently comparable. The proposed 20% target remains unapproved. Repository fixtures are synthetic only.

Durable monitor and relay state inputs now refuse multiply linked mutable files and detect unstable bounded reads. Stable identical local receipt replay remains available after interrupted link publication. This strengthens local alert integrity; actual independent custody, approved external delivery and staffed escalation remain required.

The mixed interruption exercise adds a signed concurrent replay burst during actual disposable n8n/API interruption and scheduled recovery. It retains the previous single-order recovery and all eight scheduled workload profiles. Review exact-head CI before accepting the implementation. The [roadmap acceptance matrix](ROADMAP_ACCEPTANCE_MATRIX.md) distinguishes repository evidence, independent review and external release decisions.

Approval and isolated-preview audit histories additionally require persisted subject membership when presenting correlated events. Correlation-key collision tests preserve the linked case/order and approval evidence while excluding unrelated records; a stale order link cannot expose current order audit context. This does not replace independent audit custody or integrity review.

### December 13 integrated validation checkpoint

PRs #125–127 retain their successful 51/51 CommerceOps jobs. PR #128's first run (49079741975) completed with 15/17 successful jobs; two obsolete missing-source fixtures and formatting caused the failures. Revision `28a8aff` passed 807 tests at 91.02% application coverage, but its browser target-size assertion failed; the subsequent revision waits for the loaded destination and records actual target geometry without changing the 24 CSS pixel threshold. Readiness requires all required checks on the current revision, not evidence borrowed from an earlier commit.

The next candidates add durable critical monitoring for missing approval subjects, store-scope revalidation after receipt-processing rollback, realistic minimized signed cold-start receipts, and checks binding reconciliation assertions to consistent saved execution action and evidence metadata. Contradictory records must remain blocked; historical assertions and legacy absent metadata retain their established semantics. The historic 4531.949 ms acknowledgment remains an unresolved causal investigation: the server logged 4530 ms for the initial receipt and 4 ms for the next new receipt. Passing later cold-start and overload exercises are non-recurrence evidence, not verified causal resolution. All original thresholds, release requirements, decision gates and authorization boundaries remain unchanged. Live Shopify/provider validation, independent review, manual accessibility assessment, offsite recovery and merchant acceptance still require the corresponding approved environments, responsible humans and evidence.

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
