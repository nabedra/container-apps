# Daemon workload design review

These raw TLA+ modules replace the monolithic Allocation review workload for the
rubric checks below. The earlier Allocation specs remain useful for reproducing
the original plan review. Each focused configuration has three machines and two
clients, explicit fault budgets, and no TLC state or depth cap. Machines are
interchangeable except where one is selected as the original owner or the
observer of a protocol. Each model covers the committed state, local runtime or
kernel state, and volatile decisions and messages relevant to its protocol. The
abstract Raft log is a linearizable state machine with a quorum condition where
loss of quorum is in scope. It keeps queued old-term proposals so apply can
validate them. These checks cover allocation protocols at L2. They do not model
internal Raft quorum transitions. They also do not exercise timed bounds,
host-systemd and Docker configuration checks, transfer of volume bytes, ingress
traffic, DNS propagation, or API byte encodings. Those criteria remain in the
respective simulation and live suites.

## Checks and controls

The standard checker uses a mutant's configuration with `Mutant = "none"` as
its matched control. Each mutant names its expected failing property in its
first line. COR-034 also has a [reachability witness](placement/witnesses/all_instances_running.cfg).
The witness must find both pods running. The no-start mutant's paired temporal
control checks completion and lets the standard mutation runner classify the
negative case while the reachability witness checks the good design directly.

| Rubric | Control configuration | Mutation |
| --- | --- | --- |
| CON-008 | [CON008_OrdinalsWithinReplicas](placement/WorkloadPlacement.cfg) | [trust_scheduler_ordinal](placement/mutants/trust_scheduler_ordinal.cfg) |
| CON-009 | [CON009_NothingAfterDelete](placement/WorkloadPlacement.con009.cfg) | [allocate_without_pod](placement/mutants/allocate_without_pod.cfg) |
| CON-010 | [CON010_NoAllocationOnIneligibleMachine](placement/WorkloadPlacement.con010.cfg) | [no_eligibility_check_in_apply](placement/mutants/no_eligibility_check_in_apply.cfg) |
| CON-011 | [CON011_IsolationHeld](placement/WorkloadPlacement.con011.cfg) | [no_isolation_check_in_apply](placement/mutants/no_isolation_check_in_apply.cfg) |
| CON-012 | [CON012_SingleOwner](placement/WorkloadPlacement.con012.cfg) | [no_owner_check_in_apply](placement/mutants/no_owner_check_in_apply.cfg) |
| COR-034 | [COR034_AllInstancesEventuallyRunning](placement/WorkloadPlacement.cor034.cfg) | [never_start_listed](placement/mutants/never_start_listed.cfg) |
| COR-042 | [COR042_DependsOnOrder](placement/WorkloadPlacement.cor042.cfg) | [ignore_depends_on](placement/mutants/ignore_depends_on.cfg) |
| REC-011 | [REC011_PendingEventuallyRuns](placement/WorkloadPlacement.rec011.cfg) | [no_repropose_after_reject](placement/mutants/no_repropose_after_reject.cfg) |
| RES-006 | [RES006_NoLeakedReservation](placement/WorkloadPlacement.res006.cfg) | [release_leaks_reservation](placement/mutants/release_leaks_reservation.cfg) |
| RES-008 | [RES008_AppQuotaHeld](placement/WorkloadPlacement.res008.cfg) | [quota_from_scheduler](placement/mutants/quota_from_scheduler.cfg) |
| RES-009 | [RES009_NoOverCapacity](placement/WorkloadPlacement.res009.cfg) | [no_capacity_check_in_apply](placement/mutants/no_capacity_check_in_apply.cfg) |
| RES-011 | [RES011_OneCapacityEventPerShortage](placement/WorkloadPlacement.res011.cfg) | [no_shortage_dedupe](placement/mutants/no_shortage_dedupe.cfg) |
| CON-013 | [CON013_OnlyCurrentGenerationStarts](rollout/WorkloadRollout.cfg) | [pull_by_tag](rollout/mutants/pull_by_tag.cfg), [retry_without_reread](rollout/mutants/retry_without_reread.cfg) |
| CON-014 | [CON014_AtMostOneSurge](rollout/WorkloadRollout.con014.cfg) | [surge_all](rollout/mutants/surge_all.cfg) |
| CON-015 | [CON015_OneCopyPerStatefulOrdinal](rollout/WorkloadRollout.con015.cfg) | [surge_stateful](rollout/mutants/surge_stateful.cfg) |
| REC-012 | [REC012_RolloutEventuallyCompletes](rollout/WorkloadRollout.rec012.cfg) | [forget_rollout_on_new_term](rollout/mutants/forget_rollout_on_new_term.cfg) |
| CON-016 | [CON016_ViewNeverRunsReleasedAllocation](reconcile/WorkloadReconcile.cfg) | [apply_older_delta](reconcile/mutants/apply_older_delta.cfg) |
| CON-017 | [CON017_StatusOnlyForCurrentAllocation](reconcile/WorkloadReconcile.con017.cfg) | [prefix_report_names_allocation](reconcile/mutants/prefix_report_names_allocation.cfg) |
| FT-013 | [FT013_NoConfirmWithoutRuntime](reconcile/WorkloadReconcile.ft013.cfg) | [failed_list_is_empty](reconcile/mutants/failed_list_is_empty.cfg) |
| FT-015 | [FT015_NoStopWithoutCommit](reconcile/WorkloadReconcile.ft015.cfg) | [stop_on_poll_failure](reconcile/mutants/stop_on_poll_failure.cfg) |
| FT-016 | [FT016_ListedContainerRestarted](reconcile/WorkloadReconcile.ft016.cfg) | [restart_needs_voter](reconcile/mutants/restart_needs_voter.cfg) |
| IDM-010 | [IDM010_RepeatedStatusHasNoEffect](reconcile/WorkloadReconcile.idm010.cfg) | [record_every_report](reconcile/mutants/record_every_report.cfg) |
| REC-001 | [REC001_AdoptNeverRestarts](reconcile/WorkloadReconcile.rec001.cfg) | [recreate_on_adopt](reconcile/mutants/recreate_on_adopt.cfg) |
| REC-014 | [REC014_NoDuplicateContainer](reconcile/WorkloadReconcile.rec014.cfg) | [adopt_only_recorded](reconcile/mutants/adopt_only_recorded.cfg) |
| REC-015 | [REC015_StatelessStartFromCache](reconcile/WorkloadReconcile.rec015.cfg) | [wait_for_voter_always](reconcile/mutants/wait_for_voter_always.cfg) |
| REC-016 | [REC016_BootFencing](reconcile/WorkloadReconcile.rec016.cfg) | [prefix_fence_on_host_boot_only](reconcile/mutants/prefix_fence_on_host_boot_only.cfg) |
| REC-017 | [REC017_ViewConvergesAfterMismatch](reconcile/WorkloadReconcile.rec017.cfg) | [ignore_digest_mismatch](reconcile/mutants/ignore_digest_mismatch.cfg) |
| RES-016 | [RES016_NoPhysicalOvercommit](reconcile/WorkloadReconcile.res016.cfg) | [start_before_remove](reconcile/mutants/start_before_remove.cfg) |
| FT-010 | [FT010_FailedStartEventuallyRetried](recovery/WorkloadRecovery.cfg) | [no_start_retry](recovery/mutants/no_start_retry.cfg) |
| FT-011 | [FT011_FailureNeverMovesAllocation](recovery/WorkloadRecovery.ft011.cfg) | [realloc_on_failed](recovery/mutants/realloc_on_failed.cfg) |
| FT-018 | [FT018_ReallocateOnlyWhenCommittedUnreachable](recovery/WorkloadRecovery.ft018.cfg) | [inherit_timer](recovery/mutants/inherit_timer.cfg) |
| FT-019 | [FT019_LostStatelessReallocated](recovery/WorkloadRecovery.ft019.cfg) | [reallocate_only_running](recovery/mutants/reallocate_only_running.cfg) |
| FT-020 | [FT020_NoConcurrentStatefulWriter](recovery/WorkloadRecovery.ft020.cfg) | [realloc_stateful](recovery/mutants/realloc_stateful.cfg) |
| FT-021 | [FT021_ForcedRemovalFreesOrdinal](recovery/WorkloadRecovery.ft021.cfg) | [force_keeps_allocation](recovery/mutants/force_keeps_allocation.cfg) |
| FT-022 | [FT022_SingleOwnerWhilePartitioned](recovery/WorkloadRecovery.ft022.cfg) | [realloc_keeps_old_row](recovery/mutants/realloc_keeps_old_row.cfg) |
| FT-023 | [FT023_ClockStepHarmless](recovery/WorkloadRecovery.ft023.cfg) | [wall_clock_unreachable_timer](recovery/mutants/wall_clock_unreachable_timer.cfg) |
| REC-018 | [REC018_StaleCopyEventuallyRemoved](recovery/WorkloadRecovery.rec018.cfg) | [keep_unlisted_containers](recovery/mutants/keep_unlisted_containers.cfg) |
| SEC-017 | [SEC017_NoStaleAllowAfterReuse](network/WorkloadNetwork.cfg) | [reuse_after_row_delete](network/mutants/reuse_after_row_delete.cfg) |
| RES-017 | [RES017_UniqueAddressOwnership](network/WorkloadNetwork.res017.cfg) | [release_block_on_leaving](network/mutants/release_block_on_leaving.cfg) |

## Protocol costs and limits

| Model | Protocol operations | Cost per operation |
| --- | --- | --- |
| Placement | Allocate, scale, delete, confirm removal, and advance a shortage episode | Allocation admission reads the row identity, machine eligibility, namespace isolation and aggregate counters, then commits one allocation and adjusts aggregate counters. Scale or delete adds one intent per affected row and work scales with the affected ordinals. Status confirmation checks one identity and frees its resource vector in the same commit. A shortage writes at most once per episode. |
| Rollout | Pin a digest, stage or reject a placement, request stop, deliver and confirm removal | One pin per generation, one admission lookup per ordinal and a per-pod surge count. One local image pull and runtime start per successful new allocation, plus retries driven by local failures. Stateful removal requires a confirmation round trip before the replacement. |
| Reconciliation | Apply a view, list Docker, adopt or start by allocation identity, remove, report | One cursor/base/digest validation per response plus work proportional to the changed rows, with full view recovery proportional to that machine's view. The removal and adoption pass scans local labelled containers and uses keyed lookup in the view. Report apply checks one allocation and status transition. |
| Failure recovery | Contact and monotonic deadline, unreachable commit, reallocation | One deadline per member tracked by the current leader. Election rebuilds deadlines from new observations. Unreachable commit and reassignment touch each affected allocation, including ones whose first start never completed. Force removal is an operator request after physical stop or equivalent fencing. |
| Network | Retire rules before address reuse, join, reserve and retire block | The conservative reuse barrier needs one acknowledgement per machine that could still hold an allow rule and retains a reservation during partitions. Join retries read the existing install identity. Block retirement frees the uniquely owned block only after the old host is gone. |

## Design findings

### Allocation identity and the A10 stop trace

The prior control loses release history when an instance, generation and
machine repeat. A speculative reallocation away from the node removes
allocation 1. The node next receives an empty view at that removal position,
then allocation 2 is committed on the same node. A delayed response still
describes the removal of allocation 1 even though allocation 2 now exists. A
container labelled with allocation 1 can be stopped once that newer response
is accepted. A container labelled with allocation 2 requires its own stop
authority. The focused model gives each row a distinct allocation identity,
checks every received response through one cursor guard and records the
highest *accepted* cursor independently of subsequent polls. Poll failures
retain the last good view. The `stop_on_poll_failure` mutation clears that
view without a commit and permits an unauthorized runtime stop.

### Stale policy and first-packet reuse

The plan's per-host atomic firewall replacement does not by itself serialize
address reuse with policy on another host. In the pre-fix model, a source
continues using the allow rule for app b, b's allocation is removed while the
source is partitioned, and app c immediately receives b's old address. A first
packet sent under that old rule reaches c. The `reuse_after_row_delete` mutant
represents that design gap. The candidate correction modeled here quarantines
the address until each possible holder of an old allow rule has acknowledged
the deny revision. Apply requires a monotonic revision so delayed or reordered
deltas cannot reintroduce the rule after acknowledgement. The model
conservatively treats every machine as a possible holder. Selecting a smaller
holder set, retaining that set across membership change, persisting the
acknowledgements, and reclaiming addresses while machines are down are
remaining protocol decisions. This proposal trades availability of an address
during a partition for first-packet safety and requires plan approval.

### Stateful force removal and reboot

A partition is compatible with a live writer. False suspicion and the old
leader's timeout are insufficient evidence of absence. Scale, rollout and
drain can create a stop intent and retain the reservation. Normal release
requires removal from the old host. Force release requires the operator to
keep the old writer stopped until the daemon can enforce a fresh linearizable
confirmation. If the operator merely observes that the container is stopped
while a stale daemon may independently restart it, that observation cannot
fence the writer. Host reboot and daemon-only restart require a new
confirmation for any stateful start. Stateless warm starts can use the
last good cache during quorum loss. Existing stateful processes can continue
running while a daemon restart adopts them. The modeled procedure relies on
the force-removal operational assumption.

### Rollout traffic and volume-bound drain

Allocation ordering, digest pinning, and stateful stop-before-start establish
conditions for a rollout but give no bound on failed client requests. The plan
still needs ordering for advertising the replacement endpoint, acknowledging
route propagation, endpoint withdrawal and connection drain before removal.
The first-packet policy model does not model these route transitions. The
stateful single-writer rule constrains volume-bound drain, but physical volume
attachment, host affinity, required placement, and reporting a blocked drain
need a workload that models those conditions explicitly.

## Evidence

Run each module with `scripts/testing/tla_check.py` against its directory and
module name on the reviewed commit. Read `summary.json` for actual constants,
fault coverage, the expected-property negative control, and exhaustion at
zero states left on queue. This directory supplies review inputs. GitHub
Actions run URLs and supporting runtime evidence remain pending.



### Reservation and deletion search projections

The reservation safety profile uses three host model values and two concurrent client-queue model values. The symmetry group permutes hosts and clients separately. Reservation mode does not pick a preferred host or a preferred queue, and the accounting invariant quantifies over each host. Other profiles keep their original names and ordering.

A confirmed release records that an old receipt exists. A duplicated receipt selects an already released allocation and reaches the no-effect path even when another allocation is now live for the same desired instance. Allocation IDs remain unique over the bounded search, and the check still compares the current reservation total to concrete live and stopping rows on each host. Keeping every historical receipt would only distinguish multiple ways to perform a duplicated no-effect transition. The resource-release mutation still removes the actual row and leaves its reservation behind. The leader, duplicate receipt, false suspicion, machine crash and start-failure budgets are unchanged.

The deletion profile uses the same host and queue symmetry. It keeps one status receipt chosen at first capture, with its allocation ID and pod incarnation. The single replay budget can be exercised against any concrete prior receipt by choosing that receipt to retain. The receipt persists after row removal and same-name recreation. Applying a replay checks both the pod incarnation and allocation ID. A separate mutant ignores the incarnation check and must violate the same property as the late-placement mutant.
