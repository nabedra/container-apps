# Guarantees

How each guarantee of [the 1.0.0 plan](../plans/1.0.0.md#guarantees) is assured: the tests T1–T8 and the live
check from its "Tests" section. The rubrics under [`docs/testing/`](testing/) hold the full pass criteria. The plan
wins over this file.

| ID | Guarantee | How it is assured |
| --- | --- | --- |
| G01 | Cluster operation is independent of administration clients | T4 `workload_lifecycle` (client disconnects mid-rollout; voters unreachable, workloads keep running from the cached view) |
| G02 | No machine is permanently privileged | T1 `cluster_lifecycle` (kill the init machine, new leader serves) |
| G03 | Committed state survives failures within the durability assumptions | Provided by OpenRaft. T1 `cluster_lifecycle` (new leader keeps committed state; backup then restore) |
| G04 | No conflicting authoritative ownership of an instance | T5 `load_and_churn` |
| G05 | Reservations never exceed allocatable capacity | T3 `blueprint_and_scheduling`, T5 `load_and_churn` |
| G06 | Isolation policies are never silently violated | T3 `blueprint_and_scheduling`, T5 `load_and_churn` |
| G07 | Stateful workloads are not replaced without fencing | Given the operator assumption that a machine is forced out (`nca machine leave --force`) only once it has stopped. T4 `workload_lifecycle` (machine loss holds stateful) |
| G08 | Reconciliation is idempotent and recoverable | T4 `workload_lifecycle` (daemon killed between container start and persist, no duplicate after restart) |
| G09 | Membership changes preserve consensus safety | T1 `cluster_lifecycle` (leave replaces a voter) |
| G10 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them |
| G11 | Core orchestration is cloud-provider agnostic | Holds by construction |
| G12 | Probing and routine peer connections stay bounded | T2 `membership_faults` (2,000 members; messages per member per period under a fixed bound) |
| G13 | Unauthorized workload connections are denied | Live check step 3 (a cross-app connection without a `Connection` is refused) |
| G14 | Persistent storage survives replacement, per driver | Live check step 6 (a persistent volume keeps its data across an instance replacement) |
| G15 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them |
| G16 | Durable webhook deliveries survive daemon failures | T6 `jobs_crons_events_webhooks` |
| G17 | Each scheduled occurrence has one authoritative run record | T6 `jobs_crons_events_webhooks` |
| G18 | A shortage is announced once: one `capacity.needed` per shortage, not one per pass | T3 `blueprint_and_scheduling` |
| G19 | Secrets never appear in logs or blueprint exports | T7 `auth_and_secrets` (a secret's plaintext appears in no export, event, log line or database file) |
| G20 | Concurrent blueprint updates cannot silently overwrite each other | T3 `blueprint_and_scheduling` |
| G21 | Installation and enrolment are retry-safe | T1 `cluster_lifecycle` (repeated join keeps one identity) |
| G22 | One image digest per deployment generation | T4 `workload_lifecycle` (rolling update with one digest per generation) |
| G23 | The daemon has no runtime dependency on Python | Holds by construction |
| G24 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them |

T8 `sdk_end_to_end` names no guarantee in the plan.

The TLA+ design review that also covered these guarantees was retired on 2026-12-07 and is archived at the git tag
`archive/design-review-2026-12-07`.
