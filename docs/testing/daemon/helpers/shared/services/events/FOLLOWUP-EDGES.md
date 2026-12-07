# Follow-up lifecycle event design

The existing [committed lifecycle design](OBSERVED-EDGES.md) owns event authority, the public envelope, and deduplication. The follow-up closes three concrete missing causes. Each change needs its own positive and old-behavior checks. The one-shot webhook repair changes only how an already received final HTTP status is returned to its caller, so it leaves the replicated protocols covered by this design.

| Record | Current missing cause | Required authority |
| --- | --- | --- |
| COR-103 | Startup, liveness and adoption can start the same allocation again. Its first-start receipt has no occurrence identity. | An enrolled worker proves one physical start with the exact current allocation, container ID and inspected runtime start identity. |
| COR-104 | The view constructs job mounts, but the worker drops job bindings and apply validates only pod definitions. A quick terminal report could retire the allocation before attachment. | An enrolled worker proves the mount for the exact run attempt and current allocation. Volume version and app scope remain checked. The attachment is ordered before retirement, and detach consumes the existing durable closing receipt. |
| COR-105, COR-119, COR-120, RES-022 | Term-local empty samples miss a placement and release between passes and lose the idle duration on leader change. No producer records the idle transition. | The Raft transaction maintaining eligibility and allocation occupancy supplies the idle episode. The transaction that publishes idle or selects shrink rechecks the exact episode and policy. |

## Pod start occurrences

Keep the existing allocation identity and legacy first-start key. Add a negotiated, authenticated occurrence receipt keyed by that allocation, the runtime container ID and a complete runtime start timestamp. Docker's list creation date has neither start semantics nor sufficient precision. Read the inspected runtime start field. A health restart and a later normal start both follow the same receipt path. A second status callback or a restarted observer reading the same physical start must use the same key.

The worker journals its exact start intent before asking the runtime to start. For an existing container the journal includes its previous start identity. On success, or on recovery after interruption, the worker requires affirmative runtime evidence of a changed start before persisting a receipt. A failure before runtime start leaves the event absent. If the present container predates observation and no journal establishes a new occurrence, its last observed start serves as a historical baseline. The worker does not infer a new event from an old Ready state. Reuse the bounded persist-before-send outbox and order the receipt before the same allocation's post-start Ready report. Preserve different occurrences while merging the latest status.

The receiving leader verifies the certificate and the exact enrolled allocation. Apply validates the current allocation and consumes the occurrence once. A late observation for an earlier assignment cannot create an event for its replacement. Once the allocation retires, that fence replaces the occurrence rows used for deduplication. Preserve the supported legacy first-start behavior for pre-activation logs and old workers.

## Job mounts and terminal attempts

The worker view already maps a job into a runnable workload with mounts and exact volume versions. Enable those references for job containers only under the new capability. Preserve the container label and durable removal journal used for pod mounts. Locate the job by the existing run identity and attempt encoded in the allocation, then recheck the committed owner and exact allocation index, current job mount, volume version and app or top-level scope before accepting attach or failure. A returned image error merely explains an image failure.

Before reporting first successful running or terminal job status, persist the mount observations from the confirmed start, with the same ordering on recovery from an exited container. A missing host path reports only the exact affected binding. A cancellation or terminal decision can also arrive from the leader while the worker's observation is still pending. Retirement preserves the precise job mount authorization for that attempt. A later affirmative receipt can establish the old attachment against that historical identity and enter the existing closing journal. It cannot change the current attempt or another mount version. A late exact removal can close it once. Worker loss by itself proves neither attach nor detach. Where an old container lacks creation-time binding metadata, no later receipt invents what it mounted.

## Continuous machine idle

An eligible subject is joined, reachable and Active, with zero allocation rows. Keep a durable timestamp and log index for each eligible empty episode. An allocation insert ends it even if a delete is committed before the next timer pass. Final release, committed eligibility recovery, and a member first becoming eligible establish a fresh episode. Removing the machine retires the subject. Stopping allocations and job attempts both occupy the machine. Preserve an eligible empty episode on leadership change and reset conservatively at new capability activation.

Track the policy version and its active interval. Pausing or replacing a policy invalidates its outstanding observation. A policy resumed after the machine was already empty counts from resume. The controller proposes a receipt only when the committed episode and the current policy have been active for the whole idle timeout. Apply rejects stale observations, claims an event once per machine episode, and rechecks the exact timeout before any state-changing shrink. Observing an idle machine does not itself require spare capacity or trigger provisioning. Shrink also checks current scope, non-voter status, lack of pending workload and the minimum machine count. Time is leader-stamped under the existing cluster clock contract.

Keep the incremental lookup on the occupied machine instead of rescanning allocations for every placement write. The state already centralizes allocation inserts and deletes, and its occupancy index can check final release. Policy changes and relevant machine state changes update their own rows. Leadership and volatile queue state are independent of the committed clock and emitted marker.

## Compatibility and controls

The new commands and changes in receipt acceptance need a distinct committed capability. Use the existing authenticated peer handshake, all current voters and learners, committed membership fencing, snapshot validation and initial activation machinery. Existing local workers may remain on legacy status reports. Their older status does not establish a newly described observation. Reject a snapshot downgrading an activated receipt protocol. A live mixed-version test must exercise admission as well as read and write behavior.

Runtime controls should independently drop the second start, discard job mount bindings, and ignore an occupancy change between samples. Full event-multiset and live mount and ingress evidence remain separate rubric obligations.

## Automatic machine and cell transition activation

The legacy drain command is the only activation path for `cell_drain`. Without a previous cell drain, registration can omit `machine.ready`, reachability recovery can emit it for the wrong cause, and an unrelated machine drain can miss its completion receipt. A fresh group should enable the committed transition rules before registering its first machine. A running group should enable them once its authenticated voters and learners all advertise support. Activation seeds drain state from the committed rows and leaves earlier event history intact. A group can continue serving a mixed cohort before activation. Once the new activation entry is committed, admission and Raft replication must fence peers that cannot decode it, even if they implement the old drain command.
