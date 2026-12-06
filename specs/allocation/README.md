# Allocation — results of the design review (phase 1)

Spec `Allocation.tla` (model `MCAllocation.tla`), rows A01–A18 of the plan's scenario register.
Branch `dr/allocation`. Status: **not green**. The safety baselines do not finish inside the
six-minute budget after two abstraction passes (state counts below), so no baseline, liveness run or
full `tla_check.py` has a verdict yet. Every mutant and the witness that were run reached their
property within the run; one design bug was found and is modelled with its fix.

## 1. Branch and verdict

- Branch `dr/allocation`, head: see the last commit on the branch.
- `tla_check.py` not run: its first step (the baselines) cannot finish (brief, "Size and stop rules").
- Last single runs: listed in section 2. TLC v1.8.0 from the pinned image, `-workers 2`.

## 2. Register rows

Baselines: `Allocation.cfg` (stateless), `Allocation.isolation.cfg`, `Allocation.stateful.cfg`,
`Allocation.surge.cfg`, and the liveness baselines `Allocation.live-a07.cfg`, `.live-a11.cfg`,
`.live-a15.cfg`. "Trace" is the counterexample length in states, from a single TLC run with the mutant's
cfg (same settings as its baseline, every property listed).

| Row | Property / goal | Kind | Baseline | Verdict | Mutant (trace) or witness (trace) |
|---|---|---|---|---|---|
| A01 | `AllInstancesRunning` | W | stateless | reached | `witnesses/all_instances_running` (8) |
| A02 | `G05_NoOverCapacity` | S | stateless | baseline not finished | `no_capacity_check_in_apply` (4) |
| A03 | `NoAllocationOnIneligibleMachine` | S (action) | stateless | baseline not finished | `no_eligibility_check_in_apply` (4) |
| A04 | `G06_IsolationHeld` | S | isolation | baseline not run | `no_isolation_check_in_apply` (4) |
| A05 | `G04_SingleOwner` | S | stateless | baseline not finished | `no_owner_check_in_apply` (4) |
| A06 | `G08_NoDuplicateContainer` | S | stateless | baseline not finished | `adopt_running_only` (6) |
| A07 | `G04_SingleOwner` | S | stateless | as A05 | as A05 |
| A07 | `StaleCopyEventuallyRemoved` | L | live-a07 | not run (size) | `keep_unlisted_containers` (not run) |
| A08 | `G07_NoConcurrentStatefulWriter` | S | stateful | baseline not run | `force_while_running` (8) |
| A09 | `ViewNeverRunsReleasedAllocation` | S (action) | stateless | baseline not finished | `no_cursor_check` (not reached in the time box) |
| A10 | `NoStopWithoutCommit` | S (action) | stateless | baseline not finished | `clear_view_without_quorum` (6) |
| A11 | `PendingEventuallyRuns` | L | live-a11 | not run (size) | `no_repropose_after_reject` (not run) |
| A12 | `OneCapacityEventPerShortage` | S | stateless | baseline not finished | `no_shortage_dedupe` (5) |
| A13 | `G22_OneDigestPerGeneration` | S | stateful | baseline not run | `pull_by_tag` (5) |
| A13 | `AtMostOneSurge` | S | surge | baseline not run | `surge_all` (not reached in 80 s: 1,067,067 states, depth 9) |
| A13 | `OneCopyPerStatefulOrdinal` | S | stateful | baseline not run | `retry_without_reread`: with every property listed it broke `ViewNeverRunsReleasedAllocation` first (8); with only its own property, not reached in 170 s (3,751,379 states, depth 9) |
| A14 | `DependsOnOrder` | S (action) | stateless | baseline not finished | `ignore_depends_on` (4) |
| A15 | `NoLeakedReservation` | S | stateful | baseline not run | `force_keeps_rows` (4) |
| A15 | `FailedStartEventuallyRetried` | L | live-a15 | not run (size) | `no_start_retry`, `reallocate_only_running` (not run) |
| A16 | `StatusOnlyForCurrentAllocation` | S | stateless | **design bug found**, fix modelled; baseline not finished | `status_by_instance` (9); `prefix_report_names_allocation` (11 in the baseline run before the fix; its own cfg was not reached in 110 s) |
| A17 | `ReallocateOnlyWhenCommittedUnreachable` | S (action) | stateless | baseline not finished | `realloc_on_hint` (4) |
| A18 | `NoPhysicalOverCommit` | S | stateless | baseline not finished | `start_before_remove` (not reached in 110 s) |

`TypeOK` is checked in every run; no run has violated it.

## 3. Baselines

All baselines: machines `{m1, m2, m3}` (model values, symmetry set `Permutations(Machines)` in the safety
baselines, none in liveness), every fault budget at 1 (`MaxLeaderChanges`, `MaxCrashes`, `MaxPartitions`,
`MaxDelays`, `MaxDups`, `MaxFalseSuspicions`, `MaxStartFailures`, `MaxQuorumLosses`), no `CONSTRAINT`.

| Baseline | Workload | Result |
|---|---|---|
| `Allocation.cfg` | `web` depends_on `db`, one slot per machine, no update, no scale, no operator change | Not finished. First version: 2,924,074 distinct states at depth 9 after 4 min, queue 2.2 M and growing. After pass 1: 1,947,653 at depth 11 after 3 min, queue 1.18 M growing. After pass 2 (and the design-bug fix): 2,603,166 at depth 12 after 5 min, queue 1.48 M growing. Killed. |
| `Allocation.isolation.cfg` | `x` (app `a`, `app` isolation), `y` (app `b`, `pod` isolation), two slots per machine | Not run (same fault set; expected the same size) |
| `Allocation.stateful.cfg` | `s0`, `s1` stateful, update to gen 2, one tag push, `s1` scaled down then up, one operator change, one forced removal | Not run as a baseline. A mutant run at its settings reached 1,179,985 distinct states at depth 8 in one minute, queue 968,238 |
| `Allocation.surge.cfg` | `w0`, `w1` stateless, update to gen 2, one tag push, `w1` scaled down then up | Not run as a baseline. A mutant run at its settings reached 1,067,067 distinct states at depth 9 in one minute, queue 823,635 |
| `Allocation.live-a07/a11/a15.cfg` | stateless workload, no symmetry | Not run: the safety baseline with symmetry does not fit |

The size comes from the product of eight one-shot faults (each one at any point, on any of three machines),
the deposed leader's proposals, the delayed slot, the status-report channel and the view sync of three
machines. Further reductions the lead may choose between (each changes what the run covers, so I did not
make them): (a) split the fault set across baselines that differ only in workload (the brief requires every
fault in every baseline); (b) apply status reports immediately and keep only their duplicates in flight;
(c) drop the deposed leader's direct proposals and keep only the delayed slot as the stale-index mechanism;
(d) a `CONSTRAINT` bounding the total number of faults spent to two or three in one behaviour.

## 4. Fairness (liveness baselines; not yet run)

`Fairness` in the spec, one mechanism per conjunct: `Schedule` (scheduler loop), `DeliverLate` and
`ApplyReport` (OpenRaft commit while a quorum exists; report resend until acknowledged), `NoticeDeposed`
(heartbeat timeout), `ServeView` and `AnswerGone` (view long-poll), `ReconcileRemove` and `ReconcileStart`
(reconcile pass), `RetryStart` (start backoff timer), `Resync` (60 s resync), `CommitUnreachable` (60 s
unreachable timer), `ReleaseInstance` and `Reallocate` (cluster reconciler loop). No fairness on faults,
healing, restart, `HearFrom`, clients or the operator.

## 5. Design bug: a status report cannot tell two allocations with the same key apart (A16)

Property `StatusOnlyForCurrentAllocation` (a committed status belongs to the allocation whose machine
reported it). Shortest trace (`Allocation.cfg`, 11 states, before the fix):

1. Init: three machines, `web` and `db` desired, nothing allocated.
2. `Schedule(web, m1)` commits `Allocate(web, m1, 1)`.
3. `Schedule(db, m2)` commits `Allocate(db, m2, 1)`.
4. `FalseSuspect(m2)`: the leader's timer fires for the live `m2`; `reachable(m2) = false` commits.
5. `ServeView(m2)`: `m2`'s view now lists `db` gen 1 (its cursor is before step 6).
6. `Reallocate(db on m2)`: the stateless row is deleted (machine committed unreachable).
7. `HearFrom(m2)`: `reachable(m2) = true` commits.
8. `ReconcileStart(m2)`: from its view (still listing `db`), `m2` starts `db` and sends report R = (`db`, gen 1, `m2`, running).
9. `ServeView(m2)`: the view no longer lists `db`; `m2` removes the container.
10. `Schedule(db, m2)`: the scheduler allocates `db` gen 1 on `m2` again, a new allocation with the same instance, generation and machine.
11. `ApplyReport(R)`: R matches instance, generation and machine of the new row and marks it Running; no container exists on `m2`.

The plan's "Status reports" rule allows step 11: it ignores only a report "whose generation or machine is not
the current allocation's". The same hole lets an old `removed` report confirm the release of a later
allocation with the same key, which deletes a stateful row while its container still runs (G07).

Proposed plan sentence (Protocol rules, "Status reports"): "A report also names the allocation it is about,
by the log index at which that allocation was committed (its `nca.alloc` label), and `apply` ignores a
report whose allocation is not the current one; a report made from a view older than the allocation is
therefore never applied to it."

Model of the fix: when `Allocate(i, m, g)` commits, every report in flight for `(i, g, m)` is marked `old`
and `apply` ignores old reports. The reverted fix is `mutants/prefix_report_names_allocation.cfg` (expects
`StatusOnlyForCurrentAllocation`). Public contract: yes. `POST /peer/v1/status` gains the allocation id
(and the `allocation` table needs a stable id or its `changed_at` exposed in the view); it needs the user's
approval. Limitation: the model marks only reports in flight at the commit; a report a machine makes
after the commit from a view older than it is not marked, which the proposed rule (compare with the
view's cursor) also covers.

## 6. Abstractions and interpretations

- Raft is one atomic commit step guarded by `quorum`; the leader is abstract. A leader change leaves a
  deposed leader (`stale`) that may commit any `Allocate(i, m, current gen)` until `NoticeDeposed`; apply
  re-checks everything (`Valid`). A delayed proposal (`late`, one slot) may carry an older generation and
  may be delivered twice (`MaxDups`).
- The unreachable timer and its commit are one step (`CommitUnreachable`, only for a machine that is down,
  partitioned or gone); `FalseSuspect` is the same commit for a live machine. A leader change only restarts
  timers, so the atomic step never shortens the delay. The mutant `realloc_on_hint` acts on the machine's
  contactability (the SWIM hint) instead of the committed flag.
- The view is the slice of committed state for one machine (its rows and the readiness of the pods its pods
  depend on), not a message history. One response may arrive late and again (`lateView`, using the
  `MaxDelays` budget); the cursor rule is the `newer` flag (a later answer makes it not newer).
- The long-poll answer and the removal half of the reconcile pass are one step (`ServeView`); the start half
  is `ReconcileStart`, which starts every startable pair at once, any subset of them failing.
- Capacity is slots; every instance takes one. Digests are small integers; the registry tag moves once.
- `Leaving` behaves as `Draining` here and is not modelled separately; operator changes and forced removal
  are only in the stateful baseline (A03 is exercised with an unreachable machine in the stateless one).
- `ForceOnlyWhenStopped` is read as "the daemon is down and no container runs" (`~up /\ no running
  container`); with a daemon that is still up, a stopped container could be started again from the cached view.
- Scale down commits the instance's stop intent in the same entry.
- Interpretation: allocation rows are keyed by instance and generation (the plan's table keys by instance),
  so that a stateless instance can surge by one generation during a rolling update.
- Ghosts: `relSeen` (releases the machine's view has seen, for A09 and A10) and `everReady` (A14).

Candidate design issue not yet checked (the stateful baseline did not run): boot fencing applies only after a
host boot. After a daemon-only restart, a stateful instance whose container is stopped (a failed start) is
started from the cached view; if the operator force-removed the machine meanwhile, that is a second writer.
The stateful baseline would show whether this needs the rule "after any daemon start".
