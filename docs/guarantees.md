# Guarantees

How each guarantee of [the 1.0.0 plan](../plans/1.0.0.md#guarantees) is assured. Everything here is taken from
the plan: the TLA+ properties from its scenario register and its frozen liveness set, the tests T1–T8 and the
live check from its "Tests" section, and the reasons for what is not modelled from its "Rules". The plan wins
over this file.

TLA+ properties are named in the register row that checks them (A = allocation, M = membership, B = blueprint,
C = cron, W = webhook, K = capacity). S is safety, L liveness, W a witness. Tests T3–T6 assert the same
invariants under the same names.

| ID | Guarantee | How it is assured | Spec |
| --- | --- | --- | --- |
| G01 | Cluster operation is independent of administration clients | T4 `workload_lifecycle` (client disconnects mid-rollout; voters unreachable, workloads keep running from the cached view) | — |
| G02 | No machine is permanently privileged | M09 (W): `ClusterServesWithoutInitMachine` is reachable. T1 `cluster_lifecycle` (kill the init machine, new leader serves) | `specs/membership/Membership.tla` |
| G03 | Committed state survives failures within the durability assumptions | Not modelled: G03 is OpenRaft's, and each spec treats OpenRaft as a linearizable log. T1 `cluster_lifecycle` (new leader keeps committed state; backup then restore) | — |
| G04 | No conflicting authoritative ownership of an instance | A05, A07 (S): `G04_SingleOwner`. T5 `load_and_churn` | `specs/allocation/Allocation.tla` |
| G05 | Reservations never exceed allocatable capacity | A02 (S): `G05_NoOverCapacity`. T3 `blueprint_and_scheduling`, T5 `load_and_churn` | `specs/allocation/Allocation.tla` |
| G06 | Isolation policies are never silently violated | A04 (S): `G06_IsolationHeld`. T3 `blueprint_and_scheduling`, T5 `load_and_churn` | `specs/allocation/Allocation.tla` |
| G07 | Stateful workloads are not replaced without fencing | A08 (S): `G07_NoConcurrentStatefulWriter`, given the operator assumption `ForceOnlyWhenStopped`; a mutant without the assumption must break G07. T4 `workload_lifecycle` (machine loss holds stateful) | `specs/allocation/Allocation.tla` |
| G08 | Reconciliation is idempotent and recoverable | A06 (S): `G08_NoDuplicateContainer`. T4 `workload_lifecycle` (daemon killed between container start and persist, no duplicate after restart) | `specs/allocation/Allocation.tla` |
| G09 | Membership changes preserve consensus safety | M06 (S): `G09_QuorumPreserved` at every step. T1 `cluster_lifecycle` (leave replaces a voter) | `specs/membership/Membership.tla` |
| G10 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them | — |
| G11 | Core orchestration is cloud-provider agnostic | Not modelled: holds by construction | — |
| G12 | Probing and routine peer connections stay bounded | Not modelled: SWIM failure detection is timing-based, and every spec takes its output as an unreliable hint. T2 `membership_faults` (2,000 members; messages per member per period under a fixed bound) | — |
| G13 | Unauthorized workload connections are denied | Not modelled: not an interleaving property. Live check step 3 (a cross-app connection without a `Connection` is refused) | — |
| G14 | Persistent storage survives replacement, per driver | Not modelled: not an interleaving property. Live check step 6 (a persistent volume keeps its data across an instance replacement) | — |
| G15 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them | — |
| G16 | Durable webhook deliveries survive daemon failures | W02 (L): `G16_EveryEventDelivered`, mutant `no_retry_after_failure`. T6 `jobs_crons_events_webhooks` | `specs/webhook/Webhook.tla` |
| G17 | Each scheduled occurrence has one authoritative run record | C02, C03 (S): `G17_OneRunPerOccurrence`. T6 `jobs_crons_events_webhooks` | `specs/cron/Cron.tla` |
| G18 | Autoscaling accounts for outstanding capacity requests | K01 (S): `G18_NoDuplicateRequest`. T3 `blueprint_and_scheduling` | `specs/capacity/Capacity.tla` (written only if machine autoscaling is not cut) |
| G19 | Secrets never appear in logs or blueprint exports | Not modelled: not an interleaving property. T7 `auth_and_secrets` (a secret's plaintext appears in no export, event, log line or database file) | — |
| G20 | Concurrent blueprint updates cannot silently overwrite each other | B02 (S): `G20_NoLostUpdate`. T3 `blueprint_and_scheduling` | `specs/blueprint/Blueprint.tla` |
| G21 | Installation and enrolment are retry-safe | M02, M03 (S): `G21_OneIdentityPerInstall`. T1 `cluster_lifecycle` (repeated join keeps one identity) | `specs/membership/Membership.tla` |
| G22 | One image digest per deployment generation | A13 (S): `G22_OneDigestPerGeneration`. T4 `workload_lifecycle` (rolling update with one digest per generation) | `specs/allocation/Allocation.tla` |
| G23 | The daemon has no runtime dependency on Python | Not modelled: holds by construction | — |
| G24 | Not stated in the plan | Deferred: concerns multiple cells, deferred with them | — |

T8 `sdk_end_to_end` names no guarantee in the plan.
