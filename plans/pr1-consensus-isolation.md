# PR1 consensus execution isolation

The four-CPU T5 trace at `d7bbf98` covered 500 mutations and ended at 2.959 s admin p99.
For 141 slow requests that returned committed log positions, the median wait between the
leader's durable append and its committed-index notification was 495 ms. The median leader
append took 0.6 ms and the median state-machine transaction took 5.3 ms. For post-kill slow
successes, the first two follower appends started 237 ms and 313 ms after the leader's durable
append. The second follower's write took 6.5 ms. The benchmark shares a four-thread Tokio
runtime among 203 simulated daemons and their network proxy tasks. The production daemon
likewise schedules OpenRaft and peer/API work on its application runtime. [Benchmark measurements](../docs/benchmarks.md)

Start OpenRaft on one process-wide Tokio runtime with at most two asynchronous workers and
a bounded, lazily started blocking pool. Each enrolled daemon's Raft handle uses it from
construction. This keeps standby promotion and demotion on the existing OpenRaft instance
and uses a constant number of executors in the 203-node process. The voters, quorum, state
machine and on-disk recovery remain OpenRaft's existing implementation. One Raft handle's
shutdown awaits its own core and ends its own watchers and network ownership. The process
executor stays available to other handles and to a newly started handle using the old node's
address. The process owns the executor until exit.

A worker with an empty Raft store starts the core and its I/O worker with periodic Raft ticks
disabled. An explicit bootstrap, recovered Raft authority on disk, or the first admissible
append or snapshot enables ticking. The authenticated sender and receiver, removal and
capability checks run before first contact can enable ticking. An active handle stays active
through promotion, demotion and departures. Reopening an empty store after a contact that
persisted no authority can start idle again. A released peer can send first contact using the
existing wire format.

Use an unregistered peer connection pool for consensus traffic, with separate quotas for the
large snapshot lane and the general peer API. The general API pool remains the entry used by
the member client and admin relay. Peer and address quotas remain finite. The pool explicitly
spawns the consensus socket dial and HTTP connection driver on the consensus runtime, even
when a caller reaches consensus from an application worker. A request still has one HTTP
connection until its response completes, and retries still require proof the request was
unsent. The listener continues serving the same routes on the same addresses. Its existing
certificate, authenticated sender, receiver, protocol capability and committed-removal checks
apply immediately before dispatch as today. No header or client data can select a privileged
lane. Bulk snapshot serialization uses bounded work independent of the consensus workers.

## Design review

The change affects scheduling and connection ownership in the L3 replicated control plane.
The existing Journal and Admin suites specify durable quorum, applied entry boundaries and
the meaning of each external reply. The focused ConsensusLane suite checks whether the new
local scheduling dependency can block progress or change those actions. It uses four machines
(three voters and one standby) and two concurrent clients. Each profile allows one leader
crash and restart and one cut to an independent voter. The two faults can overlap and take
away quorum. The search also includes one stop/reopen of the standby at the same endpoint,
one block/recovery for each queue or listener fault in its respective profile, one abstract
new term and one learner add/remove. The progress profile permits both general and bulk queues
to stay blocked and permits the separate TLS/HTTP listener to become unavailable. Incoming
requests still depend on that listener, including on released peers. The model abstracts
quorum durability, election and certificate validation and has no real-time assumptions.
[ConsensusLane suite](../docs/testing/daemon/helpers/shared/control/consensus-lane)

| Obligation | Evidence |
|---|---|
| FT-004 | `FT004_NoEffectFromStoppedHandle` and `FT004_RetiredLeaseIsolated` detect delayed work delivered to the reopened handle or a retired lease that changes the new pool. |
| FT-005 and REC-006 | `FT005_AppliedBeforeSuccess` detects success before apply. `FT005_NoQuorumFromOldReply` detects reuse of a delayed response as evidence for a new attempt. The Journal suite checks persistence and entry boundaries, including partial-apply and early-ack mutants. |
| FT-008 and COO-005 | `FT008_NoUnavailableAfterHandoff` detects treating an ambiguous or lost reply as definitely unsent. The Admin suite checks forwarding and waits for the receiving voter's local applied position. |
| COO-003 | `COO003_StaleTermHasNoEffect` detects a delayed old-term completion changing the current term's work. OpenRaft's election rule is abstracted. |
| COO-010, SCA-007 and SCA-013 | `COO010_DispatchIndependentOfPoolLoad` and `SCA007_CoreAppliesUnderLoad` check dispatch eligibility and eventual core apply with reachable ingress, a stable quorum and fair core work. T5 measures latency and convergence. |
| REC-007 | `REC007_AdmissibleContactWakesCore`, `REC007_ResumeDurableCore` and `REC007_BootstrapWakesCore` cover wake from first contact, persisted authority and explicit bootstrap. Catch-up duration is measured separately. |
| SEC-036 | `SEC036_AuthenticatedCurrentDispatch` and `SEC036_NoUnauthorizedWake` cover invalid certificate, mismatched sender or receiver, stale membership/capability and premature wake. TLS validation itself stays in the transport. |

Both released and isolated-runtime nodes speak the same wire format with the same role,
certificate, endpoint and capability requirements. There is no activation flag or negotiated
format. The executor schedules internal futures and never creates an additional send, grants a
vote, changes a state-machine action or acknowledges a pending write. Placing an existing
operation on another worker adds scheduling delays within the existing transition relation.

The operating cost is a single runtime per process and one bounded pool per permitted lane per
Raft handle. An established connection adds no executor startup or dial to a Raft request.
When the elected leader and a quorum remain reachable, occupied general or bulk queues leave
consensus dispatch enabled. The fairness clauses apply to core work and explicit bootstrap.
The model permits a stalled listener, client or scheduler to prevent the next response.

TLC explores each profile exhaustively with terminal quiescence allowed. The suite's witnesses
include two outstanding writes during a simultaneous crash and partition, both writes applying
during queue saturation and a standby stop, a blocked listener leaving work pending, a durable
write with a lost reply, an RPC queued during learner removal, and a retired lease returning
while the reopened handle has a new lease held. Replay witnesses cover a duplicate reply after
apply and a delayed old-term reply during a new attempt. Mixed-wire witnesses cover a released
peer and first contact with a dormant handle. The mutants cover shared slots, blocked apply,
early success, falsely definite failure, each dispatch fence, stale completion and lease
ownership, and all three startup paths. The review remains unverified until the manual
`daemon-design` workflow reports exhaustive runs and matching counterexamples at the reviewed
commit.
