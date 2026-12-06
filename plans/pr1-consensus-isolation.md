# PR1 Raft timer parking

The four-CPU T5 trace at `d7bbf98` covered 500 mutations and ended at 2.959 s admin p99.
For 141 slow requests that returned committed log positions, the median wait between the
leader's durable append and its committed-index notification was 495 ms. The median leader
append took 0.6 ms and the median state-machine transaction took 5.3 ms. For post-kill slow
successes, the first two follower appends started 237 ms and 313 ms after the leader's durable
append. The second follower's write took 6.5 ms. The benchmark shares a four-thread Tokio
runtime among 203 simulated daemons and their network proxy tasks. The production daemon
likewise schedules OpenRaft and peer/API work on its application runtime. [Benchmark measurements](../docs/benchmarks.md)

## Selected implementation

Commit `c13105eb18b725fbb471c39125c797ac356eb360` parks idle Raft timers on the existing
application runtime and uses the existing connection pools. A fresh ordinary member with an
empty Raft store starts its core and I/O worker with periodic Raft ticks disabled. An explicit
bootstrap, local applied position or Raft recovery record starts with ticks enabled. An
admissible nonempty append or snapshot enables ticking before dispatch. The
authenticated sender and receiver, removal and capability checks run before first contact can
enable ticking. Empty heartbeats and vote requests still reach the core. An active handle
stays active through promotion, demotion and departures. Reopening an empty store after a
contact that persisted no authority can start idle again. A released peer can send first
contact using the existing wire format.

The final tested commit, `4c7b0fb`, also moves large peer view codec work off the application
workers (`dd81f0d`), wakes definitely unsent forwarding attempts on an observed leader change
(`7b2019e`), and gathers private view inputs in one SQLite snapshot (`248f6a6`).
[Forwarding design and verification](pr1-forward-watch.md) · [Benchmark measurements](../docs/benchmarks.md)

## Executor and pool prototypes

The discarded prototype put every OpenRaft handle on a process-wide Tokio runtime with at
most two asynchronous workers and a bounded, lazily started blocking pool. Promotion and
demotion used the existing OpenRaft instance. Shutting down one handle ended its core,
watchers and network ownership. The process kept the runtime available for the other handles
and for a replacement at the same address.

The prototype used an unregistered pool for consensus sockets, with separate quotas for
snapshots and the general peer API. It ran the dial and HTTP driver on that runtime. The
listener used the existing routes, TLS identity, sender and receiver checks, capability and
committed-removal fences. The scratch T5 runs reached 1.880 s p99 with separate pools and all
timers enabled, and 3.622 s with idle timers parked. The PR1 implementation retains the
original runtime and pools. [Benchmark measurements](../docs/benchmarks.md)

## Design review

The existing Journal and Admin suites specify durable quorum, applied entry boundaries and
the meaning of each external reply. The ConsensusLane suite models timer activation and the
prototype's scheduling and connection ownership in the L3 replicated control plane. It uses
four machines (three voters and one standby) and two concurrent clients. Each profile allows one leader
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
| COO-010, SCA-007 and SCA-013 | `COO010_DispatchIndependentOfPoolLoad` and `SCA007_CoreAppliesUnderLoad` check the prototype's dispatch eligibility and eventual core apply with reachable ingress, a stable quorum and fair core work. T5 measures latency and convergence. |
| REC-007 | `REC007_AdmissibleContactWakesCore`, `REC007_ResumeDurableCore` and `REC007_BootstrapWakesCore` cover wake from first contact, persisted authority and explicit bootstrap. Catch-up duration is measured separately. |
| SEC-036 | `SEC036_AuthenticatedCurrentDispatch` and `SEC036_NoUnauthorizedWake` cover invalid certificate, mismatched sender or receiver, stale membership/capability and premature wake. TLS validation itself stays in the transport. |

The mixed-wire checks use the same endpoint, role, certificate and capability requirements
for both peers. Tick activation is local to the receiving handle. In the prototype's progress
profile, occupied general or bulk queues leave consensus dispatch eligible when the leader
and a quorum remain reachable. The fairness clauses apply to core work and explicit
bootstrap. A stalled listener, client or scheduler can still prevent a response.

TLC explores each profile exhaustively with terminal quiescence allowed. The suite's witnesses
include two outstanding writes during a simultaneous crash and partition, both writes applying
during queue saturation and a standby stop, a blocked listener leaving work pending, a durable
write with a lost reply, an RPC queued during learner removal, and a retired lease returning
while the reopened handle has a new lease held. Replay witnesses cover a duplicate reply after
apply and a delayed old-term reply during a new attempt. Mixed-wire witnesses cover a released
peer and first contact with a dormant handle. The mutants cover shared slots, blocked apply,
early success, falsely definite failure, each dispatch fence, stale completion and lease
ownership, and all three startup paths. The manual design run at
`4bd88c3550006fa951822815cf465ed47f4f6dd3` exhausted all five baseline profiles and matched
all 16 mutant/control pairs and 12 positive witnesses. Startup and first-contact obligations
apply to the selected timer change. Dispatch independence from separated queues characterizes
the prototype. T5 supplies the measured latency. The final manual design run on
`4c7b0fb211fc4703060dae3ac18d1777e50d5c85` passed ConsensusLane and all 11 other scoped suites.
[Original design verification](https://github.com/nabedra/container-apps/actions/runs/47704056354) · [Final ConsensusLane job](https://github.com/nabedra/container-apps/actions/runs/47713419547/job/146284230090)
