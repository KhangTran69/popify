# Controlled pilot preparation — approval pending

This is a decision aid for the original M6/M9/M12/M15/M18 requirements. No participants, owners, traffic forecasts, authorizations, or measured merchant outcomes are assumed. Use only synthetic disposable fixtures until the corresponding scope is approved. See [release gates](RELEASE_GATES.md) and [operational handover](OPERATIONAL_HANDOVER.md) for the controlling criteria.

| Area | Repository preparation | External evidence still needed |
| --- | --- | --- |
| Workload | The five fixed CI profiles plus a bounded synthetic arrival-offset plan, real HTTP/n8n, zero unapproved actions, existing queue and acknowledgement checks | Agreed aggregate traffic histogram, case mix, burst lengths, retries, network topology and sustained arrival rates; measured representative deployment results |
| Accessibility | Keyboard and axe journeys, 320 CSS-pixel reflow checks, existing horizontal data-table regions | Independent manual 200% text resize, 400% browser zoom, screen-reader navigation and announcements, contrast, keyboard focus and role journeys |
| Privacy | Minimal data collection, aggregate inventory, small cohort suppression, no case identifiers in pilot value reports | Approved access roles, lawful collection scope, retention/deletion and incident procedures, disclosure review, approved error rubric |
| Recovery | Encrypted disposable full-stack drill, verified restore point and loss-to-service chronology, custodian health checks | Independent storage/key custody, actual coordinated RPO and RTO, approved restore/rollback rehearsal |
| Monitoring | Durable alert outbox, receipt-based relay, independent scheduler watchdog | Named primary and backup owner, independent escalation route, confirmed external delivery, failure and recovery |
| Value | Local active handling-time/error calculator and explicit reporting minimum | Agreed baseline and observed cohorts, equivalent work mix, active-time method, independently reviewed errors and feedback, actual commercial decision |
| Sustainability | Handover, monthly risk review and quarterly restore/accessibility/capacity rehearsal | Named owners and backups, real maintenance effort, cost, operational history and expansion decision |

## Workload and manual review preparation

Collect only approved aggregate arrival counts and timing distributions, without customer, merchant, order or case identifiers. Translate them into synthetic offsets for a disposable fixture; preserve the original fixed profiles and report the synthetic scope. Use the original 500 ms acknowledgement and 120-second normal queue p95 limits; the custom exercise does not replace the fixed overload or mixed criteria. Record actual arrival counts, schedule intervals, backlog, retries, error outcomes, environment and drain time. Do not execute the harness against real merchant records or external integrations.

For manual accessibility review, use the actual approved staging role journeys: login/logout and session revocation; support intake including validation and correction; queue navigation and scrollable tables; reviewer decision, stale evidence conflict, and recovery; administrator account management and auditor denial. Record browser, screen reader, viewport, zoom, input method, observed focus/announcement, defect severity and reproduction against the exact revision. Do not mark a review complete from automated scans or the 320 CSS-pixel exercise.

## Pilot evidence and decision

Before a controlled single-store pilot, the authorized owner must record consent/scope, permitted data, roles, retention/deletion, escalation, measurement method and stop criteria. Agree comparable baseline/observed cohorts, active handling time rather than workflow elapsed time, one assessed case denominator and the error rubric before collection. Use the privacy owner's explicit reporting minimum; do not publish overlapping or undersized cohorts. The proposed 20% median reduction target remains proposed until accepted. Record actual feedback using the approved method; do not put raw feedback or participant identifiers in Git. The local calculator does not decide M9 or M12.

For monthly review record the actual responsible owner, backup, exact evidence and next review date; for quarterly review record the isolated restore, manual accessibility, and representative workload findings, unresolved defects and follow-up owner. For M15/M18 consider verified reliability, risks, measured operating costs, maintenance hours, sustainable coverage and evidenced buyer demand. Multi-store expansion and commercialization remain separately authorized decisions. Do not collect live provider credentials or enable live actions for this preparation.

For audit accountability, verify the independently held keyed checkpoint and document custody, scope, retention and discrepancies before the controlled pilot. A repository test with synthetic audit rows does not prove the actual record set is complete or externally immutable.

Before operator-supplied pilot evidence is reported, apply the agreed reporting minimum to missing measurement and assessment coverage as well as measured and error cohorts. A small nonzero complement suppresses the cohort; incomplete but reportable cohorts still cannot establish the comparative target. Keep the raw evidence private.

## Independent review and measurement procedures

Record each review in the approved private evidence register with revision, environment, scope, reviewer, observation date, actual result, severity, reproduction or evidence reference, owner and follow-up. Do not use names or private identifiers in repository fixtures or CI logs. A result can remain unknown; never fill an absent observation with a synthetic success.

| Review | Procedure and evidence to retain |
| --- | --- |
| Security | Independently review the current migration and restricted grant contract, direct and gateway startup, role separation, revocation, CSRF and stale approval conflicts, signed intake and replay, external-processing configuration, private ingress/egress, dependency findings, audit custody and recovery. Reproduce with synthetic identities on an approved isolated target. Record unresolved findings and whether the original release gate is met; the repository checks are supporting evidence only. |
| Manual accessibility | On approved synthetic staging, traverse each role journey with keyboard only, then the agreed screen reader/browser. Verify navigation landmarks, accessible names, error announcements, focus after rejection or stale decisions, reflow, 200% text resize and 400% zoom, contrast, and horizontal scrolling confined to data tables. Record observed behavior and exact defect steps instead of simply copying automated pass results. |
| Representative workload | Obtain approved aggregate arrival distributions, case mix, duplicate and retry rates, burst lengths, operating hours and deployment topology. Construct identifier-free synthetic plans and record actual HTTP acknowledgements, scheduled queue waits, failures, observed poll intervals and backlog. Compare the normal profile to the original 500 ms and 120 s p95 thresholds; preserve the fixed overload/mixed regression limits separately. |
| Merchant pilot and value | Obtain separate authorization, scope, approved collection/retention, consent or other approved participation basis, error rubric and matched workload definition. Record active handling time consistently (exclude unattended queue wait), error assessment coverage, aggregate counts and approved feedback. Use the existing local privacy-suppressed calculator. Do not collect or process actual merchant records for repository validation. |
| Operational ownership | Record primary and backup role assignments, independent alert and custody paths, actual coverage windows, change/incident authority and escalation route. Review monthly operating evidence and quarterly restore, accessibility and capacity findings. Unknown or unassigned ownership remains open. |

## Operating cost and capacity assessment

Run `python -m scripts.operating_cost tests/fixtures/operating-cost-synthetic.json` for the documented synthetic example. The same offline input contract supports a separately approved private aggregate assessment for one measured period. Supply `scope` (synthetic/operator_supplied), `measurement_basis` (estimate/observed), `period_days`, three-letter currency notation, all expense categories in integer minor currency units (hosting, backup_and_storage, monitoring_and_alerting, support_tools, labor, other), and all maintenance categories in integer minutes (routine_operations, incident_response, releases_and_upgrades, reviews_and_rehearsals). Supply budget_minor_units and available_maintenance_minutes only when independently agreed for the same period; otherwise use null. Unknown expense or effort values must be null, not zero. The calculator reports known subtotal, missing categories, complete total where available and budget/capacity balance only where supported. A negative balance identifies a planning constraint, not a decision rule. Record actual source and allocation method, currency/period, backup coverage and review ownership separately; do not include individual wages, staff names, customer data, raw receipts, secrets or identifiable timesheets. Do not treat estimates or synthetic output as observed expenditure or a sustainability decision.

Synthetic workload artifacts now include actual request-start timing observations against the intended order and independent support arrival schedules, including p95 and maximum scheduling delay. Use these to assess how well the harness reproduced its intended arrival shape; a queue pass alone does not establish representative traffic. Invalid negative/nonfinite queue or acknowledgment observations and incomplete arrival timing evidence are refused. No new timing acceptance threshold is imposed. The 320 CSS-pixel browser checks now run the existing axe assertions at that actual viewport, and record layout measurements separately instead of reporting an unexecuted scan as zero violations. Manual text resizing, zoom and screen-reader review remain required.

For the operational stability review, record private watchdog observations using the approved time window/cadence and report missing intervals explicitly. Review observed degradation, staffing coverage and actual maintenance/incident effort alongside the existing cost assessment. Do not extrapolate an uptime percentage from sampled watchdog states or treat an empty observation window as successful operation.

### Comparable work mix and aggregate synthetic arrival plans

The existing local value calculator also accepts `--require-comparable-mix` with a top-level scope, optional supplied target, required operator reporting minimum, and `strata` instead of the two top-level cohorts. The only accepted categories are order_review, order_status, damaged_item, refund, cancellation and other. Each present category contains the original baseline and observed cohort objects. Assign each eligible case to one category once, use the same active-time method/error rubric and comparable inclusion rules in both periods, and independently verify the assignment and absence of overlap. The calculator checks complete category coverage and exact proportional case mix using integer cross-products (different cohort sizes may match), computes medians from the pooled individual timing samples, and suppresses comparative results when work mix differs or evidence is incomplete. A privacy-suppressed stratum suppresses both pooled reports; no per-category counts or durations are exported. The older aggregate format remains a descriptive summary, not proof of comparable case mix. A matched mix is not proof of causal improvement or gate approval. The proposed 20% target remains unapproved.

The existing disposable arrival-plan loader accepts a bounded aggregate histogram instead of explicit offsets: scope, bin_seconds (1–60), placement (burst or spread), deadline_seconds and ordered bins containing start_seconds, orders, independent_support. Starts are relative synthetic seconds aligned to the bin width, never real timestamps. Each nonzero operator-supplied cell must meet an explicitly approved reporting minimum; synthetic inputs omit the reporting minimum. Burst places arrivals at the start of a bin, spread distributes them deterministically within the bin. Neither represents actual within-bin order or individual traffic. Existing bounds (100 arrivals per input stream, offsets through 600 seconds and drainage deadline through 900 seconds) and the empty disposable mock database requirement are preserved; paired support is still generated by the harness. The existing burst CI fixture is expressed in the histogram form with exactly the same offsets and acceptance criteria. Do not publish or import identifying or overlapping real-world cohorts; the actual approved representative workload and independent evidence remain outstanding.

The automated browser checks now exercise an actual 1280×420 short desktop viewport, Tab through the fixed navigation to sign-out, and sample whether focused controls are within the visible viewport and not completely covered by other content. The sidebar is independently scrollable on desktop so the bottom controls remain reachable at reduced viewport height. The checks also sample focus visibility at mobile scrollable queues/accounts, authorization denial return, and support error correction. This is targeted automated evidence for the WCAG 2.2 AA focus-not-obscured requirement, not full manual conformance, browser zoom or assistive-technology evaluation.

The custom synthetic arrival harness optionally accepts `--arrival-parallelism 1–4` (default 1). The original fixed workload profiles remain serial and keep their established criteria; the existing serial burst test is retained. The additional concurrent-bursty CI profile uses the same bounded histogram with four permitted concurrent arrival tasks. It records actual task-start offsets paired with each planned arrival, including possible start reordering, and peak observed concurrent tasks (including their replay/conflict checks, not a count of simultaneous HTTP sockets). A concurrent exercise must actually observe overlap before being accepted as concurrent evidence. All existing persistence, replay, first-attempt, no-execution, queue, acknowledgment and drainage checks still apply. No real host or merchant records are used. A representative workload can still need independently approved larger or longer tests; the fixture is bounded and not a claim of deployed capacity.

The local value, arrival-plan and operating-cost file readers now reject final-file symlinks, nonregular inputs, empty/oversized and changing files. Operator-supplied evidence requires an owner-only input file with one filesystem link in an owner-only directory; synthetic repository fixtures remain compatible. These are local input safeguards, not evidence that a supplied scope is authorized or anonymized. The required comparable-mix CLI emits a privacy-safe report but exits 2 if the supplied case mix is different, incomplete or suppressed; unstratified input remains rejected in that mode. Do not interpret a successful file read or descriptive report as approval of the pilot, budget or target.

The additional duplicate-bursty synthetic profile sends simultaneous identical signed order and support requests rather than only sequential replays. It uses the existing custom-plan guard, at most two arrival tasks and two HTTP requests per task. It verifies one accepted and one duplicate order receipt with the same durable ID, matching support case IDs, existing conflicting support replay checks, one processed record per identity, unique drafts and pending approvals. Support timing conservatively includes the slower response of each indistinguishable pair; duplicate-order acknowledgment latency is reported separately from new intake. All established workload profiles and acceptance thresholds are retained. The new exercise is disposable only, not representative merchant evidence.

Automated preview and managed staging browser checks now reject every detected violation in the existing WCAG A/AA tag set, rather than filtering by selected rule or impact. The preview visits delivery and failure queues, saved order/case/delivery details, a routing error and a real oversized-form response. User text-spacing overrides (line height 1.5, letter spacing 0.12em, word spacing 0.16em and paragraph spacing 2em) exercise selected operator journeys at desktop and narrow widths. These automated checks cannot establish full WCAG 2.2 AA conformance; retain independent manual review and assistive-technology evidence.

### Derive active handling time from bounded relative observations

The offline calculator also accepts a `sessions` variant, illustrated by `tests/fixtures/pilot-sessions-synthetic.json`. Run `python -m scripts.pilot_value tests/fixtures/pilot-sessions-synthetic.json --require-session-evidence`. Each fixed work category has baseline and observed cohorts with positive integer measurement_revision and error_rubric_revision fields and a cases list. Each case has ordered nonoverlapping relative integer millisecond intervals (start_ms, end_ms, kind active or waiting) and one error assessment (true, false or null). Null intervals denote missing time; waiting-only observations are missing, not zero time. Unattended gaps and waiting are excluded; only active intervals are summed. No identifiers, absolute timestamps, raw messages or free-text evidence fields are accepted. All cases remain in the denominator. Existing matched work-mix, completeness, private-file and reporting-minimum controls apply to the derived aggregate, and different declared protocol/rubric revisions suppress comparisons. Raw intervals and individual durations are never exported by the report. Agree actual measurement procedures, case selection/uniqueness, independent error rubric and privacy scope before any authorized collection. Revision equality is not proof of observer accuracy or comparability. No default improvement target or gate approval is introduced.

The mixed outage fixture supplements normal and overload traffic exercises with actual HTTP receipt durability under stopped workers, an API restart and subsequent scheduled drain. Report outage-inclusive elapsed times separately; this is not representative production availability or capacity evidence.

The value calculator compares exact medians from the decoded numeric observations; session observations retain exact millisecond arithmetic internally. The supplied improvement target is evaluated before conversion to the displayed numeric percentage. An exactly matching target passes; a smaller improvement does not gain a rounding tolerance. This preserves the distinction between the descriptive calculation and a merchant-approved goal; no default target, scope approval or raw observation export is introduced.

### Capture preregistered active-handling observations locally

After an independently approved observation protocol, the new offline capture command can preregister the same count of observations per fixed work category in both phases. It has no network or application connection. Use a dedicated existing owner-only directory outside the repository; never put identifiers, messages, references or merchant data into the terminal commands or Git. Start with a synthetic dry run:

```sh
mkdir -m 700 /path/to/private-capture
python -m scripts.pilot_capture /path/to/private-capture init --scope synthetic \
  --stratum order_review=2 --stratum damaged_item=2 \
  --measurement-revision 1 --error-rubric-revision 1
python -m scripts.pilot_capture /path/to/private-capture record order_review baseline
python -m scripts.pilot_capture /path/to/private-capture status
```

Run record only when the observer starts the actual case; the timer starts in active mode after a durable recording marker. Enter waiting for externally blocked time, pause for unobserved gaps, active to resume, and finish-ok, finish-error or finish-unassessed according to the previously agreed rubric. Only relative monotonic milliseconds are stored. Every planned case must be completed or explicitly marked missing using the missing command with its fixed category and phase; optional --error ok/error/unassessed records an independent error assessment even if timing is missing. An interrupted recording is never restarted as a new timed observation: mark the original slot missing first. No unfinished slot can be silently dropped or retimed. Once all slots are finalized, use export, then python -m scripts.pilot_value /path/to/private-capture/evidence.json --require-session-evidence. Initialization and export refuse overwriting existing files; private state changes are locked and durably published.

For an approved operator-supplied exercise use --scope operator_supplied, the approved --minimum-reportable-cases and --confirm-approved-protocol; a supplied target remains optional. The confirmation flag does not establish actual consent, privacy approval, representativeness, uniqueness, observation accuracy or business acceptance. Only the aggregate calculator report is suitable for review under its existing disclosure controls; retain raw timing evidence privately according to the separately approved retention policy. This capture method is intentionally sequential and balanced by category, and does not claim to support simultaneous observers or unmatched work mixes.


### Independently selected preregistration and export evidence

For a separately approved observer protocol, initialize a new private capture with
the existing options and `--bind-plan`. Before recording any cases, run
`python -m scripts.pilot_capture CAPTURE_DIR plan`. The no-clobber private
`plan.json` contains the fixed cohort counts, protocol revisions, scope, reporting
minimum, any approved target and a random capture generation. Have the independent
reviewer check the plan against the approved protocol and retain the selected
copy in approved separate custody before collection. Never put this private plan
or its generation identifier in Git or logs.

For bound captures, supply `--expected-plan-file REVIEW_PLAN` to every
`record`, `missing` and `export` command. A missing or different plan fails
before changing a case, including after an interrupted observation. The observer
cannot silently switch the denominator, rubric, target or capture generation.
After collection, the reviewer may run
`python -m scripts.pilot_capture CAPTURE_DIR seal --expected-plan-file REVIEW_PLAN --output REVIEW_DIR/export-seal.json`
to bind the exact finalized exported bytes in a separate private directory.
Retain both selected files using the approved independent custody procedure.
Evaluate with
`python -m scripts.pilot_value CAPTURE_DIR/evidence.json --require-session-evidence --expected-plan-file REVIEW_PLAN --expected-export-digest-file REVIEW_DIR/export-seal.json`.
The calculator reports matching status without printing the generation or digest.
A changed plan or export returns an error before releasing a report; incomplete
or privacy-suppressed observations retain the existing comparison rules. Legacy
unbound inputs remain available for descriptive analysis and are not equivalent
to this verification.

Matching files establish only consistency with the supplied plan and selected
export. Separate directory paths alone do not establish independent custody,
observer accuracy, prior approval, disjoint actual cases or merchant participation.
The external reviewer must establish those facts and review any discrepancy;
no local command evaluates a release or commercial decision.

Private operator evidence, recovery-generation selection and alert receiver
binding inputs now share bounded descriptor reads that reject final-file links,
private parent aliases, additional hardlinks and name or directory substitution
during parsing. This is a local consistency check in trusted directories, not
proof of independent ownership or remote immutability.


### Arrival fidelity of representative synthetic exercises

Scheduled-workload results distinguish executor task starts from actual HTTP
invocations. For simultaneous replay, the earliest of the two actual HTTP
invocations is attributed to the logical arrival; both response latencies retain
their existing checks. Task-start observations remain available to diagnose
harness overhead. The custom-plan option
`--max-arrival-start-delay-seconds SECONDS` checks the largest actual request
start delay against a separately agreed fidelity bound before the command can
succeed. The check uses the unrounded measured delay; displayed values may be
rounded. No new default is imposed on the fixed CI profiles and none of the
original queue, acknowledgment, drain or mock-action gates change. A supplied
bound does not establish that a fixture represents real merchant traffic.


For a finalized operator-evidence evaluation, include
`--require-finalized-operator-evidence` with both independently selected plan
and export digest files. This mode rejects synthetic scope and unbound or
unsealed input before releasing a report, and returns nonzero for incomplete
or noncomparable observations. A valid report still does not establish
merchant participation, independent ownership, accuracy, approved target or
release authorization. Privacy suppression remains controlling, including
suppressed error cells; obtain any necessary error review through the
approved private process. Legacy descriptive analysis remains available.

The observer now checks the selected plan and durable recording marker again
after the interactive timing session, before saving its completed case.
A changed plan or capture cannot silently finalize that observation; inspect
the private state, preserve the original recording marker and mark the
interrupted case missing using the originally selected plan. The seal checks
the validated export against the exact canonical finalized capture, avoiding
type-coercing equality. Do not repair or re-time a missing observation to
obtain a complete report.

When a stale support form conflicts with an already saved request, review the
saved case before deliberately preparing a separate draft. Preparation preserves
valid entered fields and assigns a replay-stable opaque key, but queues nothing.
Only a subsequent explicit queue submission can create the new inquiry. Include
this conflict/correction journey in the agreed error rubric and active handling
observation protocol; do not infer an actual handling-time improvement from CI.

### Selected measurement protocol

For a new bound capture, the approved measurement method and error rubric may
be selected as one exact, owner-only UTF-8 document (maximum 65,536 bytes).
Keep the document in a separate approved private directory, with no customer
or participant identifiers. Initialize with `--bind-plan --protocol-file`
and the selected file path. Supply `--expected-protocol-file` on plan publication,
recording, missing observations, export, sealing and evaluation. The capture
and preregistration bind the exact bytes; changing even a document with the
same numeric revisions blocks the operation, including finalization of a
running observation. Resolve an interrupted observation as missing using the
original approved protocol; never retime it.

For strict finalized evaluation add `--require-selected-protocol` to
`--require-finalized-operator-evidence` and supply all three independently
selected files (plan, export digest and protocol). Legacy descriptive captures
remain readable through the existing modes but cannot satisfy the new selected
protocol mode. The report discloses only whether the protocol matched, never
its text or digest. This comparison does not establish independent custody,
participant uniqueness, actual consent, error assessment quality or an
approved M9/M12 decision. Actual protocol and scope approval are still required.
