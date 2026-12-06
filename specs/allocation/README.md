# Allocation — results of the design review (phase 1)

Spec `Allocation.tla` (model `MCAllocation.tla`), rows A01–A18 of the plan's scenario register.
Branch `dr/allocation`. **Status: partial, not green.** No safety baseline has finished exhaustively,
including the split-fault variants; no liveness run and no `tla_check.py` run was made. What is
established: the witness and most mutants reach their property; two design bugs were found and fixed
(A16 found by TLC; the boot-fencing one accepted by the lead and then confirmed by its reverted-rule mutant).
The split variants `Allocation.machine.cfg` and `Allocation.consensus.cfg` show no violation down to depth 18.

## 1. Branch and verdict

- Branch `dr/allocation`; the head is the last commit of the branch (see the lead's report).
- `tla_check.py`: not run. Its first step runs every baseline exhaustively (eight baselines at up to 900 s
  each); none finishes in budget, so it would end `not-run` or `fail` after hours. Per-variant TLC results
  are given instead.
- All numbers below are single TLC runs, `-workers 2`, pinned image, through `~/nca/bin/tlc-slot`.

## 2. Variants (all safety variants: three machines as model values, symmetry set, no `CONSTRAINT`)

| Cfg | Workload | Faults at 1 | Faults at 0 | Result |
|---|---|---|---|---|
| `Allocation.cfg` | stateless (`web` depends_on `db`), one slot per machine | all eight | none | NOT finished (record): 2,603,166 distinct states, depth 12, after 5 min; queue 1,478,092 and growing |
| `Allocation.machine.cfg` | stateless | crash, partition, false suspicion, start failure | leader change, delay, duplicate, quorum loss | NOT finished: 3,824,333 distinct states, depth 18, after 6 min; queue 1,477,669 and growing; stopped to leave time for the others |
| `Allocation.consensus.cfg` | stateless, up to two operator changes (cordon or drain) | leader change, delay, duplicate, quorum loss | crash, partition, false suspicion, start failure | NOT finished: 5,783,964 distinct states, depth 18, after 9 min (540 s limit); queue 1,765,597 and growing; no violation up to that depth |
| `Allocation.isolation.cfg` | `x` (app `a`, `app` isolation), `y` (app `b`, `pod` isolation), two slots per machine | consensus group | machine group | not run (time) |
| `Allocation.stateful.cfg` | `s0`, `s1` stateful; update to gen 2; tag push; `s1` down then up; one operator change; one forced removal | machine group | consensus group | not run as a baseline (time); an earlier all-faults run at this workload reached 1,179,985 states at depth 8 in 1 min |
| `Allocation.surge.cfg` | `w0`, `w1` stateless; update to gen 2; tag push; `w1` down then up | consensus group | machine group | not run as a baseline (time) |
| `Allocation.live-a07.cfg` | stateless, no symmetry | partition, crash (rule 6) | the other six | not run (time) |
| `Allocation.live-a11.cfg` | stateless, no symmetry | leader change, delay, duplicate (rule 6) | the other five | not run (time) |
| `Allocation.live-a15.cfg` | stateless, no symmetry | start failure, crash (rule 6) | the other six | not run (time) |

**Fault pairs explored in no finished run.** No run has finished, so strictly none. In the split design, once
the variants finish, the 16 pairs across the two groups {leader change, delay, duplicate, quorum loss} ×
{crash, partition, false suspicion, start failure} are explored only by `Allocation.cfg`, which does not
finish. The stateful workload sees no consensus fault, and the surge and isolation workloads see no machine
fault.

**Register rows that lose a fault their scenario names** under the split:
- A03: "a stale index proposes onto an ... unreachable or removed machine": the stale index (consensus group)
  never meets an unreachable machine (machine group) or a forced removal (stateful only). Only the cordoned and
  draining cases are covered (`Allocation.consensus.cfg`).
- A16: a *duplicated* status report (duplicate, consensus group) after a reallocation (needs a machine
  fault). Only a delayed report (the report channel) is covered, in `Allocation.machine.cfg`.
- A17: "the leader changes during the unreachable delay" (leader change × false suspicion or partition).
  Only the flapping hint is covered.
- A08: the stateful workload has no leader change or quorum loss.

## 3. Register rows

Trace lengths are in states. "Earlier" marks a run from the first round, at the all-faults settings
before the split; its cfg now points at a split variant and was not rerun.

| Row | Property / goal | Kind | Variant | Verdict | Mutant (trace) or witness (trace) |
|---|---|---|---|---|---|
| A01 | `AllInstancesRunning` | W | machine | reached (earlier, all faults: 8) | `witnesses/all_instances_running` |
| A02 | `G05_NoOverCapacity` | S | consensus | not finished (no violation to depth 18) | `no_capacity_check_in_apply` (earlier: 4) |
| A03 | `NoAllocationOnIneligibleMachine` | S | consensus | not finished (no violation to depth 18) | `no_eligibility_check_in_apply` (earlier: 4) |
| A04 | `G06_IsolationHeld` | S | isolation | not run | `no_isolation_check_in_apply` (earlier: 4) |
| A05, A07 | `G04_SingleOwner` | S | consensus, machine | not finished in either (no violation to depth 18) | `no_owner_check_in_apply` (earlier: 4) |
| A06 | `G08_NoDuplicateContainer` | S | machine | not finished | `adopt_running_only` (earlier: 6) |
| A07 | `StaleCopyEventuallyRemoved` | L | live-a07 | not run | `keep_unlisted_containers` (not run) |
| A08 | `G07_NoConcurrentStatefulWriter` | S | stateful | not run | `force_while_running` (earlier: 8); `prefix_fence_on_host_boot_only` (10; control not run) |
| A09 | `ViewNeverRunsReleasedAllocation` | S | consensus | not finished (no violation to depth 18) | `no_cursor_check` at consensus settings: broke `NoStopWithoutCommit` first (8 states: the stale view drops a live allocation and the reconciler stops it), so it does not count for A09 yet; it needs a cfg listing only its property (not rerun, time) |
| A10 | `NoStopWithoutCommit` | S | consensus | not finished (no violation to depth 18) | `clear_view_without_quorum` (earlier: 6) |
| A11 | `PendingEventuallyRuns` | L | live-a11 | not run | `no_repropose_after_reject` (not run) |
| A12 | `OneCapacityEventPerShortage` | S | consensus | not finished (no violation to depth 18) | `no_shortage_dedupe` (earlier: 5) |
| A13 | `G22_OneDigestPerGeneration` | S | stateful | not run | `pull_by_tag` (earlier: 5) |
| A13 | `AtMostOneSurge` | S | surge | not run | `surge_all` not reached at surge settings in 230 s (2,515,780 states, depth 13) |
| A13 | `OneCopyPerStatefulOrdinal` | S | stateful | not run | `retry_without_reread` (not reached earlier in 170 s with only its property listed) |
| A14 | `DependsOnOrder` | S | consensus | not finished (no violation to depth 18) | `ignore_depends_on` (earlier: 4) |
| A15 | `NoLeakedReservation` | S | stateful | not run | `force_keeps_rows` (earlier: 4) |
| A15 | `FailedStartEventuallyRetried` | L | live-a15 | not run | `no_start_retry`, `reallocate_only_running` (not run) |
| A16 | `StatusOnlyForCurrentAllocation` | S | machine | not finished; design bug fixed | `status_by_instance` (earlier: 9); `prefix_report_names_allocation` (11, the all-faults baseline before the fix) |
| A17 | `ReallocateOnlyWhenCommittedUnreachable` | S | machine | not finished | `realloc_on_hint` (earlier: 4) |
| A18 | `NoPhysicalOverCommit` | S | machine | not finished | `start_before_remove` not reached at machine settings in 230 s (2,184,142 states, depth 17) |

`TypeOK` (no mutant, listed with `\* no-mutant`) has held in every run.

## 4. Fairness (liveness cfgs; not run)

Weak fairness only, one conjunct per mechanism of the frozen table: `Schedule` (scheduler loop),
`DeliverLate` and `ApplyReport` (OpenRaft commit while a quorum exists; report resend until acknowledged),
`NoticeDeposed` (heartbeat timeout), `ServeView` and `AnswerGone` (view long-poll), `ReconcileRemove` and
`ReconcileStart` (reconcile pass), `RetryStart` (start backoff timer), `Resync` (60 s resync),
`CommitUnreachable` (60 s unreachable timer), `ReleaseInstance` and `Reallocate` (cluster reconciler loop).
None on faults, healing, restart, `HearFrom`, clients or the operator.

## 5. Design bugs

### A16: a status report cannot tell two allocations with the same key apart (found by TLC; fix accepted)

Shortest trace (`Allocation.cfg` before the fix, 11 states): (1) Init. (2) `Schedule(web, m1)`.
(3) `Schedule(db, m2)`. (4) `FalseSuspect(m2)`: `reachable(m2) = false` commits. (5) `ServeView(m2)`: its view
lists `db`. (6) `Reallocate`: the `db` row on `m2` is deleted. (7) `HearFrom(m2)`: reachable again.
(8) `ReconcileStart(m2)`: `m2` starts `db` from its view and sends R = (`db`, gen 1, `m2`, running).
(9) `ServeView(m2)`: `m2` removes the container. (10) `Schedule(db, m2)`: a new allocation with the same
instance, generation and machine. (11) `ApplyReport(R)` marks the new row Running; no container exists.

Plan fix (accepted by the lead): every allocation is named by `allocated_at`, the log index of its
`Allocate`; reports, `RecordStatus` and a report-confirmed `Release` carry it; `apply` ignores a mismatch;
containers carry `nca.allocated_at`. Model: when `Allocate(i, m, g)` commits, the reports in flight for
`(i, g, m)` are marked old and `apply` ignores them (a report made after the commit from an older view is
not marked; the plan's rule covers it). Reverted fix: `mutants/prefix_report_names_allocation.cfg`.
Public contract: yes (peer status API, `allocation` table, container labels); the lead has put it in the plan.

### A08: boot fencing only after a host boot (accepted by the lead without a checker run)

After a daemon-only restart, a stateful instance whose container is stopped (a failed start) was started
from the cached view; if the operator force-removed the machine meanwhile, that is a second writer. Plan rule
now: after ANY start of the daemon it starts a stateful instance only after a voter has confirmed its
allocation. Model: `Crash` fences the next start whatever its kind. Reverted rule:
`mutants/prefix_fence_on_host_boot_only.cfg` (expects `G07_NoConcurrentStatefulWriter`, lists only that
property) breaks it at the settings of `Allocation.stateful.cfg` (2,137,992 states, depth 10, 10-state trace,
1.5 min). Its control (the fixed design at those settings) was not run, because the stateful baseline was not
run. The trace: (1) Init. (2) `Schedule(s0, m1)`. (3) `ServeView(m1)`: the view lists `s0`. (4) `Crash(m1)`,
daemon only. (5) `RemoveMachine(m1)` with force: the daemon is down and no container runs, so
`ForceOnlyWhenStopped` holds. (6) `Schedule(s0, m2)`. (7) `ServeView(m2)`. (8) `ReconcileStart(m2)`: `s0` runs on
`m2`. (9) `Restart(m1)`: daemon restart, no host boot. (10) `ReconcileStart(m1)`: under the old rule `m1` starts
`s0` from its cached view before any voter answers `gone`. Two writers.

## 6. Abstractions and interpretations

- Raft is one atomic commit step guarded by `quorum`; the leader is abstract. A leader change leaves a
  deposed leader (`stale`) that may commit any `Allocate(i, m, current generation)` until `NoticeDeposed`;
  apply re-checks everything (`Valid`). A delayed proposal (`late`, one slot) may carry an older generation
  and may be delivered twice.
- The unreachable timer and its commit are one step (`CommitUnreachable`, for a machine that is down,
  partitioned or gone); `FalseSuspect` is the same commit for a live machine. A leader change only restarts
  timers, so the atomic step never shortens the delay. `realloc_on_hint` acts on contactability (the SWIM
  hint) instead of the committed flag.
- The view is the slice of committed state for one machine (its rows and the readiness of the pods its pods
  depend on). One response may arrive late and again (`lateView`, under the `MaxDelays` budget); the cursor
  rule is the `newer` flag.
- The long-poll answer and the removal half of the reconcile pass are one step (`ServeView`); the start half
  (`ReconcileStart`) starts every startable pair at once, any subset failing.
- Capacity is slots, one per instance. Digests are small integers; the tag moves once.
- `Leaving` behaves as `Draining` and is not modelled separately. Scale down commits the stop intent in the
  same entry. `ForceOnlyWhenStopped` is read as "the daemon is down and no container runs".
- Allocation rows are keyed by instance and generation (accepted into the plan by the lead).
- Ghosts: `relSeen` (releases the machine's view has seen; A09, A10) and `everReady` (A14).
- The split of the fault budgets is the lead's decision; `Allocation.cfg` keeps every fault and is the record
  that the full combination does not finish.
