# Wake forwarding retries when the observed leader changes

A follower can spend an existing 100 ms retry pause or a TLS checkout waiting on a leader that its own Raft watcher has already replaced. Subscribe to that watcher before choosing the leader. An update wakes the existing pause. During checkout, it can also return the unsent request to leader selection. When the observed target stays the same, use the same retry pause, leader-selection budget, and overall transport timeout as before. No peer can supply a new routing hint and the request, reply, and TLS wire formats are unchanged.

## Handoff and ownership

`RaftHandle::propose_with` keeps one leader receiver for all attempts. `Pool::checkout` owns an idle connection, a dial result, or a connection still reaching HTTP readiness. These operations have no access to the request body or method. A canceled checkout returns its unused connection to the existing pool, including when a successful dial has already placed its unused loan into an unconsumed oneshot. Per-address dial limits and idle caps still apply. The dial task releases its credit independently of the caller.

`Pool::exchange_checked` checks the same watch immediately at HTTP handoff. Hyper 1.12 queues the request synchronously in `try_send_request` before returning its response future. The watch read guard orders the check and handoff, then drops before any I/O wait. Once that operation may have queued the user request, a watcher change neither aborts the response nor starts a second submission. Hyper returning the original request proves it was never serialized and permits the existing retry behavior. An authenticated `not the leader` reply also proves there was no proposal under the existing API. Other lost, timed-out, or ambiguous responses keep their original outcome and are never forwarded again automatically. A successful response still waits for the follower's local applied index as before.

The leader-selection budget remains the larger of the proposal timeout and twice the maximum election timeout. The forward attempt still uses the original proposal timeout plus one maximum election timeout, measured across checkout, send and response. With no changed watch, a stall entirely in checkout keeps the conservative `unknown_outcome` at that transport deadline. The optimization does not reduce a retry timer, convert that timeout into `unavailable`, or bypass forwarded write visibility.

## Design review

The compact `ForwardWatch` model refines the transport-side handoff represented in `ConsensusLane.delivery`. It has three symbolic voters, two concurrent clients, one old-leader stop and recovery, one other-voter partition and recovery, and a single election. Each observer can lag the actual election independently. The symbolic term change represents a changed observation. The runtime compares the full leader observation at handoff, including a no-leader observation or a higher term on the same machine. The model checks reply classification and abstracts the follower's subsequent local apply wait, which the implementation and directed fixture cover. It covers the unchanged wait through a transport deadline and the new scheduling choices around handoff. Existing Raft quorum, durability, snapshot, capability and authenticated-peer checks are treated as the existing transport/state-machine contract. Neither this model nor the local fault fixture proves a numeric latency bound.

| Record or invariant | Property | Negative control |
| --- | --- | --- |
| FT-008 | `FT008_UnavailableMeansNotCommitted` | Classify a possible handoff as definitely unsent after a watch change |
| COO-004 forwarding refinement | `COO004_NoDuplicatePossibleSubmission` | Reselect after a watch change during a sent request and hand off a second possible mutation |
| Watch-aware checkout | `ForwardUsesObservedLeader` | Handoff with an already superseded watch value |
| Known response | `ForwardKeepsKnownCompletion` | Discard an inspected committed answer after a watch change |

The witnesses reach successful redirect before handoff, success from the original in-flight response after a watch change, an unknown response whose mutation commits after a possible handoff, and an unchanged checkout that expires with an unknown outcome and zero possible submissions. The last witness retains the previous conservative transport classification. The suite declares no search constraints. The hosted controls, witnesses and named mutants are pending.

The real TLS fixture uses three loopback Raft voters and controlled TLS endpoints. It checks a term change before checkout, a proven-unsent retry, ten unkeyed writes redirected with no old endpoint request, abandonment of two simultaneous dials, a superseded loan already posted into its oneshot, a partial send, a committed reply dropped across the watch change, explicit identical-key replay, and the unchanged transport and leader-wait deadlines. Only the disposable fixture injects watch schedules. The candidate itself trusts the original Raft leader watcher and makes no probes to discover a different leader.
