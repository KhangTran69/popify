# PoPify roadmap risk register

## Baseline and evidence

The [roadmap foundation](ROADMAP_FOUNDATION.md) records the November 25, 2026 baseline at `1fa9420c68986b6afc272a85c383ad641bb62a14`. On December 8, 2026, the stacked review baseline was `4e10e04`, the merge commit of [PR #55](https://github.com/KhangTran69/popify/pull/55). Its tree-equivalent source commit `a1b5ca8` passed all 13 jobs in [CommerceOps run 47947221729](https://github.com/KhangTran69/popify/actions/runs/47947221729), including **382 regression tests with 89.96% coverage**, dependency audit, PostgreSQL contention and PITR, automated accessibility, private staging verification and all five workload profiles. These results describe disposable CI environments. The continuation's exact-head results and concurrent-load artifact must be checked separately; they do not inherit this historical result.

| Synthetic workload | Order acknowledgment p95 | Order queue p95 | Support queue p95 | Seconds from start to empty |
| --- | ---: | ---: | ---: | ---: |
| Steady | 63.695 ms | 58.250 s | 40.872 s | 355.670 |
| Overload | 13.445 ms | 85.195 s | 40.780 s | 298.509 |
| Mixed | 39.122 ms | 54.571 s | 61.671 s | 247.377 |
| Sustained | 9.019 ms | 52.482 s | 52.037 s | 535.099 |
| Sustained with dispatch | 9.689 ms | 0.062 s | 0.174 s | 525.989 |

Order acknowledgment came from HTTP requests. The queue figures use synthetic workload events and actual n8n execution. Each profile finished with zero backlog. See [release gates](RELEASE_GATES.md) for the original workload criteria and required representative evidence.

## Open risks and prioritized backlog

Priority orders the remaining work by impact and dependency. Owner roles indicate who should own the evidence after assignment. All assignments below are open.

| Priority | Risk and impact | Existing mitigation | Remaining work and required evidence | Owner role |
| --- | --- | --- | --- | --- |
| 1 | Incorrect authorization or unsafe operator access could expose records or permit an unintended action. | Managed identities, role checks, session revocation, evidence-bound decisions, a validated trusted-proxy address boundary, PostgreSQL audit mutation guards, dependency audit and automated security regression coverage. | Assign independent review, separate database roles, verify immutable off-host audit retention, confirm protected identity and break-glass procedure, and verify deployed HTTPS and ingress. | Security reviewer and operator administrator, unassigned |
| 2 | Source-host or key loss could make recovery impossible. | Encrypted logical and physical PostgreSQL recovery, n8n restore and isolated key-use exercises. | Verify independent backup and key custody, rehearse host loss on the approved target, and measure operational RPO ≤24 hours and RTO ≤4 hours. | Backup custodian and recovery operator, unassigned |
| 3 | Queue, database or alert failures could interrupt work without an actionable escalation. | Private metrics, durable local outbox, local handoff tests and scheduled interruption exercises. | Assign an escalation owner, verify approved external delivery and recovery, and record availability and worker health on the approved host. | Operations and escalation owner, unassigned |
| 4 | Incorrect handling of customer data or an external processor could expose records beyond the approved scope. | Mock-first execution, minimized intake fields, read-only inventory and opt-in gating for external classification. | Approve access, retention, deletion and incident procedures, review external processing, then verify only the authorized Shopify development store and provider sandbox. | Data owner and integration maintainer, unassigned |
| 5 | Unrepresentative test traffic or inaccessible controls could hide issues before a pilot. | Scheduled synthetic profiles, an eight-producer loopback intake/worker curve, PostgreSQL contention checks and automated browser checks. | Run representative workload tests with approved traffic and manually verify keyboard, screen reader, zoom, contrast and role-specific journeys against the WCAG 2.2 AA target. | Capacity reviewer and accessibility reviewer, unassigned |
| 6 | Pilot or expansion decisions could rely on synthetic elapsed time instead of measured business outcomes. | Aggregate synthetic lifecycle evidence derived from persisted decisions, attempts and audit events. | Agree the merchant baseline, handling-time and error rubric, scope and feedback process. Record the controlled pilot and independently review the value and expansion decisions. | Merchant pilot lead and business owner, unassigned |
| 7 | Routine reviews could lapse when ownership, staffing or maintenance resources change. | The [operational handover](OPERATIONAL_HANDOVER.md) defines daily, weekly, monthly and quarterly work and release rollback. | Assign named owners and backups, conduct and record the reviews and rehearsals, and assess actual maintenance burden and budget before the sustainability decision. | Maintainer and operations owner, unassigned |

Review risks monthly. Record the assigned owner, current evidence, next review date and changes in priority. This register supplies M1 inputs. The seven original continue, defer or cancel decisions remain with the authorized decision makers.

The [controlled pilot preparation](PILOT_READINESS.md) maps technical prerequisites to the remaining external evidence. Its owner assignments and approval decisions remain unfilled. Synthetic arrival plans, reflow checks, privacy-suppressed value summaries and scheduler/recovery receipts do not satisfy the operational or business gates by themselves.

The keyed audit checkpoint candidate provides a read-only integrity comparison prerequisite for risk 1. External immutable retention, independently held checkpoint/key custody and security review remain outstanding; no real audit data is collected by CI.
