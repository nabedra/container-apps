# Design for committed lifecycle events

The existing event taxonomy spans state owned by Raft, state observed by individual workers, and the lifetime of a daemon process. The repair keeps the existing event payload envelope, sequence ordering, transaction and watch rules. It assigns each event to the authority that can verify its cause.

## Cluster facts people can already verify from committed state

| Record | Trigger | Durable transition |
| --- | --- | --- |
| COR-103 | Applying a changed blueprint | Emit blueprint.applied in the revision transaction once for the newly committed revision. Reconciling an identical apply back to the same revision can still restore imperative edits. |
| COR-103 | All desired, non-stopped current-generation replicas in an app become Ready | Maintain an app readiness edge scoped to the current app identity. An app reaching Ready emits app.ready. Its first loss of a required Ready replica while ready emits app.degraded. A later recovery establishes a fresh Ready edge. |
| COR-103 | A revision converges, or one of its desired allocations fails before convergence | Maintain separate emitted markers for reconciliation and pre-convergence failure per revision. Check the desired current-generation replica counts and absence of old or stopping allocations for the revision before declaring convergence. A failure from a superseded allocation does not mark the active revision failed. |
| COR-105 | A joined machine changes committed reachability | Keep machine.lost in the transition from reachable to unreachable. In the same transaction, derive the first lost machine and last recovery per cell from joined members. Emit the corresponding cell edge, including removal of an unreachable machine when that changes the cell's state. |
| COR-105 | Machine join, drain, idle and suspicion | Join becomes usable on the committed joined transition and emits the ordered join/ready pair. Drain completion and autoscaled idle recheck the committed eligible subject and its transition generation. Suspicion records the SWIM incarnation that was observed, with a durable deduplication marker and a recheck that the machine is still a valid subject. |

The status apply path accepts a report only for its current machine, generation and allocation log index. Status commands that leave committed facts unchanged should skip aggregate work. Readiness counts should use per-pod indexes or an equivalent bounded transaction projection. Apply, scale, release and status can otherwise turn a placement pass into repeated fleet scans. Derive and update the status row, transition marker and appended event inside the same non-awaiting SQLite transaction. Once a Raft entry was applied, replay returns the prior outcome or ignores its index before running these effects again. Commit the marker alongside the event so watch retention never controls de-duplication.

Wording in the inventory leaves several cases unspecified. The reviewer should decide whether a deliberately stopped or zero-replica app starts a Ready cycle, whether a rollout's temporary reduction counts as degradation, whether a revision that emitted failed may later emit reconciled, what makes an empty cell drained, and how machine reachability recovery affects machine readiness events. The table proposes one durable factual origin per cause. The proposed edge definitions need review before implementation.

## Workload and ingress facts

The pod.started event follows a successful worker runtime start. A pre-start Starting notification only records intent. The volume.attached, volume.detached, and volume.failed events follow the completed runtime operation, its confirmed release, or its definitive error. Route readiness requires an ingress machine to apply routing successfully while the target has a Ready upstream. A route that was Ready emits route.failed when committed target readiness falls to zero. A type declaration, requested blueprint, allocation assignment, health hint or partial response gives insufficient evidence for these events.

Send new observations over the authenticated peer status path with an explicit observation identifier. Scope the reports to the certificate's machine. Allocation observations carry app, pod, generation, allocated-at index, and the relevant volume identity. Route observations carry the exact route resource version and an authorized ingress machine identity. Validate the worker still names the relevant committed allocation or route before updating the state. Preserve observations through resend against ambiguous replies using the same persist-before-send acknowledgement discipline. An ordinary latest-status overwrite must preserve a started or failed attachment observation. Stale reports from an earlier allocation, route, or unregistered machine cannot affect a new subject.

Any new command shape or change to the effects of an existing replicated command requires a feature activation boundary. Old workers may continue reporting allocation status. Their reports give no evidence of a newly described runtime outcome. Old voters must stay on the original event producers until the feature is proven on every relevant participant and activation commits. A restored activated snapshot retains the markers and activation state.

## Local and synthetic events

Daemon start, listener readiness, graceful shutdown, and startup or fatal Raft failure use each daemon's existing local event table. A process killed before observing a signal cannot write a terminal fact. The fixed startup and shutdown paths record only when they own the corresponding transition. The existing retention rule preserves the largest event sequence.

A webhook test persists an admitted one-shot record on the delivering node, uses the existing HTTP path, and updates the record with the resulting status or transport error. Its reserved event sequence is zero and neither event log allocates sequence zero. A process lost before finalizing can leave an unknown outcome in history. Normal delivery workers only read subscribed events and have no reason to resend the test row.

## Design review obligations

The existing Events model and lost_on_suspicion mutant cover the baseline COR-105 invariant. The replicated-workload refinement still needs model coverage for reports reordered across a takeover, a dropped acknowledgment and resend, worker restart, resource delete and reuse, stale generation and allocation incarnation, retention of the event before replay, and activation while older peers exist. Model comparison should include two reporting machines, one leader change, two callers, and committed Ready/lost/recovery or volume/route edges before and after the fault. Each committed cause must either emit in its transition or remain pending with durable provenance, with at most one emitted event per edge. A rejected stale report has no event effects.

The local changes are exercised with real SQLite, Raft failure, restart, and HTTPS fixtures. Full rubric verdicts for the replicated scopes are independent from these local results.
