------------------------------ MODULE Capacity ------------------------------
(***************************************************************************)
(* Machine autoscaling requests of Nabedra Container Apps 1.0.0           *)
(* (plans/1.0.0.md: "Specs" row capacity/Capacity.tla, register rows      *)
(* K01-K05, guarantee G18; SDK reference "scaling": MachineAutoscaling,   *)
(* autoscaling.requests.acknowledge / fail, capacity.* events).            *)
(*                                                                         *)
(* The leader evaluates shortages (pending demand that no eligible        *)
(* machine can take), commits capacity requests, and the on_expand         *)
(* webhook carries them to an external provisioner, which acknowledges,   *)
(* fails, provisions a machine (that joins with the request's join token) *)
(* or never answers (the request expires). In-flight requests count as    *)
(* coverage in committed state, so neither a repeated evaluation nor a    *)
(* deposed leader requests the same shortage twice. Scale-down cordons    *)
(* and drains an idle machine before its terminate request (on_shrink),   *)
(* never shrinks a voter and never goes below min_machines.               *)
(*                                                                         *)
(* Raft is one linearizable log: every action of the current leader      *)
(* reads committed state and commits atomically (Architecture: "Writes",  *)
(* `apply` re-checks). A deposed leader keeps proposing from a stale view *)
(* until it notices; its proposals travel in a set channel, are delayed,  *)
(* and `apply` re-checks them. Time is not modelled: every time a command *)
(* needs is stamped by the leader (Protocol rules: "Time"), and the       *)
(* expiry timer may fire at any moment a request is in flight.            *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    InitAlloc, MaxMachines, MaxLateAlloc, MaxDuplicateProposals,
    Machines,               \* the autoscaled pool
    Voters,                 \* the pool's Raft voters; never a scale-down candidate
    InitActive,             \* machines joined and Active at the start
    Instances,              \* pod instances that create demand, one slot each
    MinMachines,            \* MachineAutoscaling.min_machines
    MaxRequests,            \* capacity request ids 1..MaxRequests (a model bound)
    MaxLeaderChanges,       \* fault budget: leader change, old leader still evaluating
    MaxDupDeliveries,       \* fault budget: duplicate on_expand webhook delivery
    MaxProvisionerFailures, \* fault budget: provisioner answers fail or never answers
    None,                   \* model value: no machine, no instance
    Mutant                  \* "none" in the baselines, a mutant name in mutants/*.cfg

VARIABLES
    \* Committed state (state.db), changed only by `apply`.
    desired,      \* [Instances -> BOOLEAN]: the instance is wanted (pod replicas)
    placement,    \* equal-size slot occupancy and the demand consuming it
    mstate,       \* [Machines -> MStates]: absent (not provisioned) .. removed
    joinedCount,  \* joins committed under each single-use request token
    rst,          \* [Ids -> ReqStates]: capacity request state
    rfor,         \* [Ids -> Instances \cup {None}]: the shortage the request covers
    nextId,       \* next request id
    \* Leaders (volatile).
    leaderUp,     \* a current leader exists
    deposed,      \* a deposed leader is still evaluating from a stale view
    \* Webhook and provisioner.
    inbox,        \* requests the provisioner has received and not yet answered
    \* Fault counters.
    leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons

vars == <<desired, placement, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
          inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

Ids == 1..MaxRequests
MStates == {"absent", "active", "draining", "terminating", "removed"}
ReqStates == {"none", "requested", "acknowledged", "fulfilled", "failed", "expired"}

TypeOK ==
    /\ lateAlloc \in 0..MaxLateAlloc /\ dupProposals \in 0..MaxDuplicateProposals
    /\ reasons \in [Ids -> 0..2]
    /\ desired \in [Instances -> BOOLEAN]
    /\ placement \in [running : SUBSET Instances, busy : SUBSET Machines]
    /\ Cardinality(placement.running) = Cardinality(placement.busy)
    /\ mstate \in [Machines -> MStates]
    /\ joinedCount \in [Ids -> 0..Cardinality(Machines)]
    /\ rst \in [Ids -> ReqStates]
    /\ rfor \in [Ids -> Instances \cup {None}]
    /\ nextId \in 1..(MaxRequests + 1)
    /\ leaderUp \in BOOLEAN
    /\ deposed \in BOOLEAN
    /\ inbox \subseteq Ids
    /\ leaderChanges \in 0..MaxLeaderChanges
    /\ dupDeliveries \in 0..MaxDupDeliveries
    /\ provFailures \in 0..MaxProvisionerFailures

Init ==
    /\ desired = [d \in Instances |-> TRUE]
    /\ placement = [running |-> {d \in Instances : InitAlloc[d] # None},
                     busy |-> {InitAlloc[d] : d \in {i \in Instances : InitAlloc[i] # None}}]
    /\ lateAlloc = 0 /\ dupProposals = 0 /\ reasons = [r \in Ids |-> 0]
    /\ mstate = [m \in Machines |-> IF m \in InitActive THEN "active" ELSE "absent"]
    /\ joinedCount = [r \in Ids |-> 0]
    /\ rst = [r \in Ids |-> "none"]
    /\ rfor = [r \in Ids |-> None]
    /\ nextId = 1
    /\ leaderUp = TRUE
    /\ deposed = FALSE
    /\ inbox = {}
    /\ leaderChanges = 0
    /\ dupDeliveries = 0
    /\ provFailures = 0

-----------------------------------------------------------------------------
(* Committed-state views (Architecture: "Scheduling"; Protocol rules:      *)
(* "Machine state": only an Active machine is eligible). One instance per  *)
(* machine.                                                                *)

HostsNone(m) == m \notin placement.busy
ActiveSet == {m \in Machines : mstate[m] = "active"}
FreeActive == {m \in ActiveSet : HostsNone(m)}
Pending(d) == desired[d] /\ d \notin placement.running
\* A shortage: a pending instance that no eligible machine can take.
Short(d) == Pending(d) /\ FreeActive = {}
ShortSet == {d \in Instances : Short(d)}
InFlight(r) == rst[r] \in {"requested", "acknowledged"}
InFlightSet == {r \in Ids : InFlight(r)}
Counted == {m \in Machines : mstate[m] \notin {"absent","removed"}}

(* The design's coverage (G18): a request covers capacity while it is in   *)
(* flight; fulfilled, failed and expired requests do not.                  *)
\* Mutant failed_request_still_covers: a failed or expired request keeps counting.
Covers(r) == IF Mutant = "failed_request_still_covers" THEN rst[r] # "none" /\ rst[r] # "fulfilled" ELSE InFlight(r)
CoverSet == {r \in Ids : Covers(r)}
CoveredFor(d) == \E r \in CoverSet : rfor[r] = d

(* apply(RequestCapacity d): the shortage is real, this instance is not   *)
(* covered, and the shortages outnumber the requests in flight.           *)
RequestOK(d) ==
    /\ Short(d)
    \* Mutant apply_skips_coverage: apply trusts the proposer and does not check coverage.
    /\ IF Mutant = "apply_skips_coverage" THEN TRUE ELSE ~CoveredFor(d)
    \* Mutant no_count_check: apply does not count in-flight requests against the shortages.
    /\ IF Mutant = "no_count_check" THEN TRUE ELSE Cardinality(ShortSet) > Cardinality(CoverSet)
    /\ nextId <= MaxRequests
    /\ Mutant = "omit_max_machines" \/ Cardinality(Counted) + Cardinality(InFlightSet) < MaxMachines

(* apply(ShrinkMachine m) = SetMachineState(m, Draining): cordon and drain. *)
ShrinkOK(m) ==
    /\ mstate[m] = "active"
    \* Mutant shrink_voter: the voter check is missing.
    /\ IF Mutant = "shrink_voter" THEN TRUE ELSE m \notin Voters
    \* Mutant shrink_below_min: the min_machines check is missing.
    /\ IF Mutant = "shrink_below_min" THEN TRUE ELSE Cardinality(ActiveSet) - 1 >= MinMachines

(* apply(TerminateMachine m): commits the on_shrink terminate request.     *)
TerminateOK(m) ==
    /\ mstate[m] = "draining"
    \* Mutant terminate_before_drain: terminate once cordoned, without waiting for the drain.
    /\ IF Mutant = "terminate_before_drain" THEN TRUE ELSE HostsNone(m)

(* apply(RegisterMachine) with the request's join token: single use.      *)
\* Mutant join_reuses_token: the request's join token is not single use.
JoinOK(r) == Mutant = "join_reuses_token" \/ joinedCount[r] = 0

(* apply(Acknowledge r): only a requested request becomes acknowledged.    *)
\* Mutant ack_resurrects: apply(Acknowledge) does not check the request's state.
AckOK(r) == IF Mutant = "ack_resurrects" THEN rst[r] # "none" ELSE rst[r] = "requested"

ApplyRequest(d) ==
    IF RequestOK(d)
    THEN /\ rst' = [rst EXCEPT ![nextId] = "requested"]     \* event capacity.requested
         /\ rfor' = [rfor EXCEPT ![nextId] = d]
         /\ nextId' = nextId + 1
         /\ inbox' = inbox \cup {nextId}                    \* on_expand delivered
    ELSE UNCHANGED <<rst, rfor, nextId, inbox>>

ApplyShrink(m) ==
    mstate' = IF ShrinkOK(m) THEN [mstate EXCEPT ![m] = "draining"] ELSE mstate

ApplyTerminate(m) ==
    mstate' = IF TerminateOK(m) THEN [mstate EXCEPT ![m] = "terminating"] ELSE mstate

-----------------------------------------------------------------------------
(* Workload (client and scheduler). The scheduler is Allocation.tla's;     *)
(* here it is one atomic, re-checked Allocate on the leader.               *)

\* A client scales up: the instance is desired again. Client action: no fairness.
ClientScaleUp(d) ==
    /\ ~desired[d]
    /\ desired' = [desired EXCEPT ![d] = TRUE]
    /\ UNCHANGED <<placement, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* A client scales down: the instance is released (Release, abstracted to one step).
ClientScaleDown(d) ==
    /\ desired[d]
    /\ desired' = [desired EXCEPT ![d] = FALSE]
    /\ IF d \notin placement.running
       THEN UNCHANGED placement
       ELSE \E m \in placement.busy :
            placement' = [running |-> placement.running \ {d}, busy |-> placement.busy \ {m}]
    /\ UNCHANGED <<mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* Scheduler pass: Allocate onto a free eligible machine.
Schedule(d, m) ==
    /\ leaderUp
    /\ Pending(d)
    /\ m \in FreeActive
    /\ placement' = [running |-> placement.running \cup {d}, busy |-> placement.busy \cup {m}]
    /\ UNCHANGED <<desired, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

-----------------------------------------------------------------------------
(* The leader's capacity pass (scaling loop): G18, K01, K02, K04.          *)

\* The current leader evaluates committed state and commits a request.
CapacityPass(d) ==
    /\ leaderUp
    /\ RequestOK(d)
    /\ ApplyRequest(d)
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, leaderUp, deposed,
                   leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* The request expiry timer: a request not fulfilled in time expires
\* (leader-stamped deadline; apply re-checks that it is still in flight).
ExpireRequest(r) ==
    /\ leaderUp
    /\ InFlight(r)
    /\ rst' = [rst EXCEPT ![r] = "expired"]                \* event capacity.failed
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

-----------------------------------------------------------------------------
(* Scale-down ordering (K05): cordon and drain, then terminate.            *)

\* The leader's shrink pass: an idle machine while nothing is pending.
ShrinkPass(m) ==
    /\ leaderUp
    /\ HostsNone(m)
    /\ \A d \in Instances : ~Pending(d)
    /\ ShrinkOK(m)
    /\ ApplyShrink(m)
    /\ UNCHANGED <<desired, placement, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* Drain: an allocation on a draining machine is released (and rescheduled).
ReleaseForDrain(d) ==
    /\ leaderUp
    /\ d \in placement.running
    /\ \E m \in placement.busy :
         /\ mstate[m] = "draining"
         /\ placement' = [running |-> placement.running \ {d}, busy |-> placement.busy \ {m}]
    /\ UNCHANGED <<desired, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* The leader commits the terminate request once the machine is drained.
RequestTerminate(m) ==
    /\ leaderUp
    /\ TerminateOK(m)
    /\ ApplyTerminate(m)
    /\ UNCHANGED <<desired, placement, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* The provisioner terminates the VM (on_shrink); the machine is removed.
ProvisionerTerminate(m) ==
    /\ mstate[m] = "terminating"
    /\ mstate' = [mstate EXCEPT ![m] = "removed"]
    /\ UNCHANGED <<desired, placement, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

-----------------------------------------------------------------------------
(* The deposed leader (fault: leader change). It keeps evaluating from a  *)
(* stale view until it notices. A stale view may show anything that was   *)
(* once true, so its proposals are any request, shrink or terminate, and  *)
(* `apply` re-checks each against committed state. Because the content is *)
(* arbitrary, a proposal delayed in the channel is the same as one applied *)
(* later, so each is one atomic step while `deposed` holds ("deposed" also *)
(* covers its proposals still in flight after it notices).               *)

DeposedRequest(d) ==
    /\ deposed
    /\ RequestOK(d)
    /\ ApplyRequest(d)
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, leaderUp, deposed,
                   leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

DeposedShrink(m) ==
    /\ deposed
    /\ ShrinkOK(m)
    /\ ApplyShrink(m)
    /\ UNCHANGED <<desired, placement, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

DeposedTerminate(m) ==
    /\ deposed
    /\ TerminateOK(m)
    /\ ApplyTerminate(m)
    /\ UNCHANGED <<desired, placement, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* Fault: the leader changes; the old one keeps evaluating until it notices.
LeaderChange ==
    /\ leaderUp
    /\ leaderChanges < MaxLeaderChanges
    /\ leaderUp' = FALSE
    /\ deposed' = TRUE
    /\ leaderChanges' = leaderChanges + 1
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rst, rfor, nextId,
                   inbox, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* Election timer: a new leader, whose state is the committed state.
Elect ==
    /\ ~leaderUp
    /\ leaderUp' = TRUE
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rst, rfor, nextId, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* The deposed leader notices (heartbeat timeout) and stops evaluating.
NoticeDeposed ==
    /\ deposed
    /\ deposed' = FALSE
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rst, rfor, nextId, leaderUp,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

-----------------------------------------------------------------------------
(* The on_expand webhook and the external provisioner (K03). Delivery is  *)
(* Webhook.tla's (committed cursor, at least once): here the request is   *)
(* in the provisioner's inbox from its commit, and the delivery delay is  *)
(* the provisioner's delay.                                              *)

\* Fault: the webhook is delivered again (lost acknowledgement, redelivery).
DuplicateDelivery(r) ==
    /\ rst[r] # "none"
    /\ r \notin inbox
    /\ dupDeliveries < MaxDupDeliveries
    /\ inbox' = inbox \cup {r}
    /\ dupDeliveries' = dupDeliveries + 1
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   leaderChanges, provFailures, lateAlloc, dupProposals, reasons>>

\* The provisioner calls autoscaling.requests.acknowledge(id), possibly
\* more than once (it keeps the message: a retry after an unknown outcome).
ProvisionerAck(r) ==
    /\ r \in inbox
    /\ AckOK(r) /\ rst[r] # "acknowledged"
    /\ rst' = [rst EXCEPT ![r] = "acknowledged"]
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rfor, nextId, leaderUp, deposed,
                   inbox, leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* The provisioner creates a machine; it joins with the request's join token.
\* apply(RegisterMachine) charges the token once; the request is fulfilled
\* if still in flight (event capacity.available). A late machine of a lapsed
\* request still joins as capacity.
ProvisionerProvision(r, m) ==
    /\ r \in inbox
    /\ mstate[m] = "absent"
    /\ inbox' = inbox \ {r}
    /\ IF JoinOK(r)
       /\ (InFlight(r) \/ Cardinality(Counted) + Cardinality(InFlightSet) < MaxMachines)
       THEN /\ mstate' = [mstate EXCEPT ![m] = "active"]
            /\ joinedCount' = [joinedCount EXCEPT ![r] = @ + 1]
            /\ rst' = IF InFlight(r) THEN [rst EXCEPT ![r] = "fulfilled"] ELSE rst
       ELSE UNCHANGED <<mstate, joinedCount, rst>>
    /\ UNCHANGED <<desired, placement, rfor, nextId, leaderUp, deposed,
                   leaderChanges, dupDeliveries, provFailures, lateAlloc, dupProposals, reasons>>

\* Fault: the provisioner answers autoscaling.requests.fail(id, reason).
ProvisionerFail(r, reason) ==
    /\ r \in inbox
    /\ provFailures < MaxProvisionerFailures \/ rst[r] = "failed"
    /\ inbox' = IF InFlight(r) THEN inbox \ {r} ELSE inbox
    /\ provFailures' = IF InFlight(r) THEN provFailures+1 ELSE provFailures
    /\ rst' = IF InFlight(r) THEN [rst EXCEPT ![r] = "failed"] ELSE rst
    /\ reasons' = IF InFlight(r) \/ (Mutant = "second_fail_overwrites" /\ rst[r] = "failed")
                  THEN [reasons EXCEPT ![r] = reason] ELSE reasons
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rfor, nextId, leaderUp, deposed,
                   leaderChanges, dupDeliveries, lateAlloc, dupProposals>>

ProvisionerSilent(r) ==
    /\ r \in inbox
    /\ provFailures < MaxProvisionerFailures
    /\ inbox' = inbox \ {r}
    /\ provFailures' = provFailures + 1
    /\ UNCHANGED <<desired, placement, mstate, joinedCount, rst, rfor, nextId, leaderUp, deposed,
                   leaderChanges, dupDeliveries, lateAlloc, dupProposals, reasons>>

-----------------------------------------------------------------------------


ApplyDuplicateProposal(d) ==
    /\ dupProposals < MaxDuplicateProposals
    /\ \E r \in Ids : rfor[r] = d
    /\ dupProposals' = dupProposals+1
    /\ ApplyRequest(d)
    /\ UNCHANGED <<desired,placement,mstate,joinedCount,leaderUp,deposed,leaderChanges,
                   dupDeliveries,provFailures,lateAlloc,reasons>>

ApplyLateAllocate(d,m) ==
    /\ lateAlloc < MaxLateAlloc /\ Pending(d)
    /\ mstate[m] = "draining" /\ HostsNone(m)
    /\ lateAlloc' = lateAlloc+1
    /\ placement' = [running |-> placement.running \cup {d}, busy |-> placement.busy \cup {m}]
    /\ UNCHANGED <<desired,mstate,joinedCount,rst,rfor,nextId,leaderUp,deposed,inbox,
                   leaderChanges,dupDeliveries,provFailures,dupProposals,reasons>>

Next ==
    \/ \E d \in Instances : ApplyDuplicateProposal(d) \/ \E m \in Machines : ApplyLateAllocate(d,m)
    \/ UNCHANGED vars
    \/ \E d \in Instances :
        \/ ClientScaleUp(d) \/ ClientScaleDown(d) \/ ReleaseForDrain(d) \/ CapacityPass(d)
        \/ \E m \in Machines : Schedule(d, m)
    \/ \E r \in Ids :
        \/ ExpireRequest(r) \/ DuplicateDelivery(r)
        \/ ProvisionerAck(r) \/ ProvisionerSilent(r) \/ \E reason \in 1..2 : ProvisionerFail(r,reason)
        \/ \E m \in Machines : ProvisionerProvision(r, m)
    \/ \E m \in Machines : ShrinkPass(m) \/ RequestTerminate(m) \/ ProvisionerTerminate(m)
    \/ \E d \in Instances : DeposedRequest(d)
    \/ \E m \in Machines : DeposedShrink(m) \/ DeposedTerminate(m)
    \/ LeaderChange \/ Elect \/ NoticeDeposed

Spec == Init /\ [][Next]_vars

\* Fairness for the liveness baseline, one mechanism per conjunct, exactly
\* the frozen liveness table's row K04:
\*  - CapacityPass: the leader's capacity pass (scaling loop);
\*  - ExpireRequest: the request expiry timer;
\*  - Elect: the election timer.
\* No fairness on clients, the scheduler, the provisioner, webhook delivery,
\* the deposed leader, or any fault.
Fairness ==
    /\ WF_vars(\E d \in Instances : CapacityPass(d))
    /\ \A r \in Ids : WF_vars(ExpireRequest(r))
    /\ WF_vars(Elect)

LiveSpec == Spec /\ Fairness

-----------------------------------------------------------------------------
(* Properties (register rows K01-K05). None reads Mutant.                  *)

\* K01, G18: no two requests in flight cover the same shortage, whether the
\* same leader evaluates it repeatedly or a deposed leader evaluates it too.
NoDuplicateRequest ==
    \A r1, r2 \in Ids :
        (r1 # r2 /\ InFlight(r1) /\ InFlight(r2)) => rfor[r1] # rfor[r2]

\* K02: a request is committed only for a real shortage (pending, no eligible
\* machine can take it) and only while the shortages outnumber the requests
\* in flight: demand growth requests the growth, not the covered part.
NewRequest(r) == rst[r] = "none" /\ rst'[r] # "none"
RequestOnlyForUncoveredDemand ==
    \A r \in Ids : NewRequest(r) =>
        /\ Short(rfor'[r])
        /\ Cardinality(ShortSet) > Cardinality(InFlightSet)

\* K03: acknowledge, fail and redelivery are idempotent: a request's state
\* only moves forward (requested, acknowledged, then one terminal state that
\* never changes), and one request yields at most one machine.
Rank(s) == CASE s = "none" -> 0 [] s = "requested" -> 1 [] s = "acknowledged" -> 2 [] OTHER -> 3
IDM013_AckIdempotent ==
    [][\A r \in Ids :
          /\ Rank(rst'[r]) >= Rank(rst[r])
          /\ Rank(rst[r]) = 3 => rst'[r] = rst[r] /\ reasons'[r] = reasons[r]]_vars

\* K05: a machine is cordoned and drained before its terminate request, and
\* a scale-down never takes a voter or goes below min_machines.
RES022_NoTerminateBeforeDrain ==
    [][\A m \in Machines :
          /\ (mstate'[m] = "terminating" /\ mstate[m] # "terminating") =>
                (mstate[m] = "draining" /\ HostsNone(m) /\ m \notin Voters)
          /\ (mstate'[m] = "draining" /\ mstate[m] # "draining") =>
                (m \notin Voters /\ Cardinality({x \in Machines : mstate'[x] = "active"}) >= MinMachines)]_vars

\* K04: when a request fails or expires and the shortage persists, a new
\* request is issued; the cluster is never left with a shortage and no
\* outstanding request. Trigger: more shortages than requests in flight
\* while request id n is the next one. Goal: a new request is issued
\* (nextId > n), or the shortage is gone. Healthy is TRUE: the only fault
\* that stops the capacity pass is a leader change, and the election timer
\* (fair) heals it; provisioner failures and duplicate deliveries do not
\* disable the pass.
UncoveredShortage == Cardinality(ShortSet) > Cardinality(InFlightSet)
Healthy == TRUE
ShortageEventuallyReissued ==
    \A n \in Ids :
        (UncoveredShortage /\ nextId = n /\ Healthy) ~> (~UncoveredShortage \/ nextId > n \/ ~Healthy)


RES021_NoDuplicateShortageCoverage ==
    [][NoDuplicateRequest' /\ RequestOnlyForUncoveredDemand]_vars
RES023_MaxMachines == Cardinality(Counted) + Cardinality(InFlightSet) <= MaxMachines
IDM014_OneMachinePerRequest == \A r \in Ids : joinedCount[r] <= 1
=============================================================================
