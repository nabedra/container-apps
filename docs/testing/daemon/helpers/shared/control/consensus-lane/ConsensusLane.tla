---------------------------- MODULE ConsensusLane ----------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS Leader, Follower, LaggingVoter, Learner, c1, c2, Clients, Profile, Mutant

Nodes == {Leader, Follower, LaggingVoter, Learner}
Faults == {"unused", "active", "recovered"}
Envelopes == {"good", "no-certificate", "wrong-sender", "wrong-receiver", "pre-capability"}
Outcomes == {"waiting", "unavailable", "unknown", "success"}
Stages == {"idle", "queued", "leader-durable", "in-flight", "quorum-durable", "applied"}
Write == [stage : Stages, outcome : Outcomes, submitted : BOOLEAN]
Rpc == [state : {"empty", "queued", "handled"}, kind : Envelopes, sender : Nodes,
        version : {"legacy", "isolated"}, request : {"append", "snapshot", "vote"}, term : 1..2, epoch : 0..1]
Startup == [active : BOOLEAN, durable : BOOLEAN, bootstrap : BOOLEAN, heldContact : BOOLEAN]
HeldResponse == [term : 0..2, replayed : BOOLEAN, duringNewAttempt : BOOLEAN]
TestsStartup == Profile \in {"startup", "bootstrap"}

VARIABLES faults, lanes, term, membership, capability, writes, call, lease, violations, startup, response

vars == <<faults, lanes, term, membership, capability, writes, call, lease, violations, startup, response>>

(* One leader-process crash, one independent link cut to the lagging voter,
   and one stop/reopen of the learner handle at the same endpoint. An active
   crash and partition may overlap. The journal and election are abstracted:
   a transfer requires an eligible quorum, and a quorum acknowledgment records
   local and follower durability together. *)
TypeOK ==
    /\ faults \in [crash : Faults, partition : Faults, stop : Faults]
    /\ lanes \in [general : Faults, bulk : Faults, ingress : Faults]
    /\ term \in 1..2
    /\ membership \in {"absent", "learner", "removed"}
    /\ capability \in BOOLEAN
    /\ writes \in [Clients -> Write]
    /\ call \in Rpc
    /\ lease \in [current : BOOLEAN, retired : BOOLEAN, returned : BOOLEAN]
    /\ startup \in Startup
    /\ response \in HeldResponse
    /\ violations \subseteq {"authentication", "membership", "capability", "term", "epoch", "lease",
                             "unauthorized-wake", "reply-term"}

Init ==
    /\ Cardinality(Nodes) = 4 /\ Cardinality(Clients) = 2 /\ Clients = {c1, c2}
    /\ faults = [crash |-> "unused", partition |-> "unused", stop |-> "unused"]
    /\ lanes = [general |-> "unused", bulk |-> "unused", ingress |-> "unused"]
    /\ term = 1 /\ membership = "absent" /\ capability = FALSE
    /\ writes = [c \in Clients |-> [stage |-> "idle", outcome |-> "waiting", submitted |-> FALSE]]
    /\ call = [state |-> "empty", kind |-> "good", sender |-> Leader,
               version |-> "legacy", request |-> "append", term |-> 1, epoch |-> 0]
    /\ lease = [current |-> FALSE, retired |-> FALSE, returned |-> FALSE]
    /\ violations = {}
    /\ startup = [active |-> ~TestsStartup, durable |-> FALSE,
                   bootstrap |-> FALSE, heldContact |-> FALSE]
    /\ response = [term |-> 0, replayed |-> FALSE, duringNewAttempt |-> FALSE]

CrashLeader ==
    /\ faults.crash = "unused"
    /\ faults' = [faults EXCEPT !.crash = "active"]
    /\ UNCHANGED <<lanes, term, membership, writes, call, lease, violations, capability, startup, response>>

RestartLeader ==
    /\ faults.crash = "active"
    /\ faults' = [faults EXCEPT !.crash = "recovered"]
    /\ UNCHANGED <<lanes, term, membership, writes, call, lease, violations, capability, startup, response>>

PartitionFollower ==
    /\ faults.partition = "unused"
    /\ faults' = [faults EXCEPT !.partition = "active"]
    /\ UNCHANGED <<lanes, term, membership, writes, call, lease, violations, capability, startup, response>>

HealFollower ==
    /\ faults.partition = "active"
    /\ faults' = [faults EXCEPT !.partition = "recovered"]
    /\ UNCHANGED <<lanes, term, membership, writes, call, lease, violations, capability, startup, response>>

(* "general" is queue saturation, not total failure of a peer listener.
   Peer ingress still needs TLS, HTTP and the associated scheduler to run.
   A disconnected listener is covered independently by "ingress". *)
LaneFault(lane) ==
    /\ lanes[lane] # "recovered"
    /\ lanes' = [lanes EXCEPT ![lane] = IF @ = "unused" THEN "active" ELSE "recovered"]
    /\ UNCHANGED <<faults, term, membership, writes, call, lease, violations, capability, startup, response>>

AliveVoters == {Follower} \cup
               (IF faults.crash = "active" THEN {} ELSE {Leader}) \cup
               (IF faults.partition = "active" THEN {} ELSE {LaggingVoter})
Elected == IF term = 1 THEN Leader ELSE Follower
Quorum == Elected \in AliveVoters /\ Cardinality(AliveVoters) >= 2
Transport == Quorum /\ lanes.ingress # "active"

ElectNextLeader ==
    /\ term = 1 /\ faults.crash # "unused" /\ Cardinality(AliveVoters) >= 2
    /\ term' = 2
    /\ writes' = [c \in Clients |-> IF writes[c].stage \in {"leader-durable", "in-flight"}
                     THEN [writes[c] EXCEPT !.stage = "queued"] ELSE writes[c]]
    /\ UNCHANGED <<faults, lanes, membership, call, lease, violations, capability, startup, response>>

Admit(c) ==
    /\ writes[c].stage = "idle"
    /\ writes' = [writes EXCEPT ![c].stage = "queued"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

AppendLocal(c) ==
    /\ writes[c].stage = "queued" /\ writes[c].outcome # "unavailable"
    /\ Elected \in AliveVoters
    /\ writes' = [writes EXCEPT ![c].stage = "leader-durable", ![c].submitted = TRUE]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

ReadyToSend(c) == writes[c].stage = "leader-durable" /\ Transport

SendAppend(c) ==
    /\ ReadyToSend(c)
    /\ Mutant # "shared-general-slot" \/ lanes.general # "active"
    /\ Mutant # "shared-snapshot-slot" \/ lanes.bulk # "active"
    /\ writes' = [writes EXCEPT ![c].stage = "in-flight"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

ObserveDurableQuorum(c) ==
    /\ writes[c].stage = "in-flight" /\ Transport
    /\ writes' = [writes EXCEPT ![c].stage = "quorum-durable"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

ApplyEntry(c) ==
    /\ writes[c].stage = "quorum-durable" /\ Elected \in AliveVoters
    /\ Mutant # "apply-on-general" \/ lanes.general # "active"
    /\ writes' = [writes EXCEPT ![c].stage = "applied"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

ReplySuccess(c) ==
    /\ writes[c].outcome = "waiting"
    /\ writes[c].stage = "applied"
       \/ (Mutant = "reply-before-apply" /\ writes[c].stage = "quorum-durable")
    /\ writes' = [writes EXCEPT ![c].outcome = "success"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

(* A request still queued for its first send can fail as definitely unsent.
   A handed-off request, including a committed request whose reply was lost,
   can only be reported as ambiguous. Once ambiguous, a retry of the core's
   own replication work can still complete on the original journal entry. *)
ReplyTimeout(c) ==
    /\ Profile = "delivery"
    /\ writes[c].stage # "idle" /\ writes[c].outcome = "waiting"
    /\ writes' = [writes EXCEPT ![c].outcome =
         IF ~writes[c].submitted \/ Mutant = "sent-is-unsent"
         THEN "unavailable" ELSE "unknown"]
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, violations, capability, startup, response>>

(* One representative response can be delayed across a term or replayed after its
   first acceptance. The other client's request remains independently pending. *)
HoldFollowerReply ==
    /\ response.term = 0 /\ writes[c1].stage = "in-flight" /\ Transport
    /\ response' = [response EXCEPT !.term = term]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, lease, violations, capability, startup>>

ReplayFollowerReply ==
    /\ response.term # 0 /\ ~response.replayed
    /\ response.term # term \/ writes[c1].stage = "applied"
    /\ LET duringNewAttempt == response.term # term /\ writes[c1].stage = "in-flight"
           staleAccepted == Mutant = "reuse-old-completion" /\ duringNewAttempt
       IN /\ response' = [response EXCEPT !.replayed = TRUE, !.duringNewAttempt = duringNewAttempt]
          /\ writes' = IF staleAccepted THEN [writes EXCEPT ![c1].stage = "quorum-durable"] ELSE writes
          /\ violations' = IF staleAccepted THEN violations \cup {"reply-term"} ELSE violations
    /\ UNCHANGED <<faults, lanes, term, membership, call, lease, capability, startup>>

AddLearner ==
    /\ membership = "absent"
    /\ Quorum
    /\ membership' = "learner"
    /\ UNCHANGED <<faults, lanes, term, writes, call, lease, violations, capability, startup, response>>

RemoveLearner ==
    /\ membership = "learner"
    /\ Quorum
    /\ membership' = "removed"
    /\ UNCHANGED <<faults, lanes, term, writes, call, lease, violations, capability, startup, response>>

HandleEpoch == IF faults.stop = "recovered" THEN 1 ELSE 0

QueuePeerRpc ==
    /\ call.state = "empty"
    /\ faults.stop # "active"
    /\ \E kind \in Envelopes, version \in {"legacy", "isolated"}, sender \in Nodes,
          request \in IF Profile = "startup" THEN {"append", "snapshot", "vote"} ELSE {"append"} :
        /\ sender # Learner \/ membership = "learner"
        /\ call' = [state |-> "queued", kind |-> kind, sender |-> sender,
                    version |-> version, request |-> request, term |-> term, epoch |-> HandleEpoch]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, lease, violations, capability, startup, response>>

(* Runtime version and the existing committed wire-capability gate are independent. *)
ActivateExistingCapability ==
    /\ ~capability /\ Quorum
    /\ capability' = TRUE
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, lease, violations, startup, response>>

RpcFences ==
      (IF call.kind \in {"no-certificate", "wrong-sender", "wrong-receiver"}
       THEN {"authentication"} ELSE {})
    \cup (IF call.sender = Learner /\ membership = "removed"
          THEN {"membership"} ELSE {})
    \cup (IF call.kind = "pre-capability" /\ capability
          THEN {"capability"} ELSE {})
    \cup (IF call.term # term THEN {"term"} ELSE {})
    \cup (IF call.epoch # HandleEpoch THEN {"epoch"} ELSE {})

DispatchPeerRpc ==
    /\ call.state = "queued" /\ faults.stop # "active" /\ lanes.ingress # "active"
    /\ LET skipped == CASE Mutant = "skip-authentication" -> {"authentication"}
                        [] Mutant = "admission-membership" -> {"membership"}
                        [] Mutant = "admission-capability" -> {"capability"}
                        [] Mutant = "accept-old-term" -> {"term"}
                        [] Mutant = "deliver-after-restart" -> {"epoch"}
                        [] OTHER -> {}
           passes == RpcFences \ skipped = {}
           admissibleContact == passes /\ call.request \in {"append", "snapshot"}
           wake == Profile = "startup" /\ ~startup.active /\
                   (admissibleContact \/ Mutant = "wake-before-validation")
       IN /\ call' = [call EXCEPT !.state = "handled"]
          /\ startup' = [startup EXCEPT
                         !.active = @ \/ (wake /\ Mutant # "wait-for-dormant-tick"),
                         !.heldContact = @ \/ (Profile = "startup" /\ admissibleContact)]
          /\ violations' = violations
                 \cup (IF passes THEN RpcFences ELSE {})
                 \cup (IF wake /\ ~admissibleContact THEN {"unauthorized-wake"} ELSE {})
    /\ UNCHANGED <<faults, lanes, term, membership, writes, lease, capability, response>>

BorrowConnection ==
    /\ faults.stop # "active" /\ ~lease.current
    /\ lease' = [lease EXCEPT !.current = TRUE]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, violations, capability, startup, response>>

StopHandle ==
    /\ faults.stop = "unused"
    /\ faults' = [faults EXCEPT !.stop = "active"]
    /\ lease' = [lease EXCEPT !.current = FALSE, !.retired = lease.current]
    /\ startup' = [startup EXCEPT !.active = ~TestsStartup, !.heldContact = FALSE]
    /\ UNCHANGED <<lanes, term, membership, writes, call, violations, capability, response>>

ReopenHandle ==
    /\ faults.stop = "active"
    /\ faults' = [faults EXCEPT !.stop = "recovered"]
    /\ startup' = [startup EXCEPT !.active = ~TestsStartup \/ (startup.durable /\ Mutant # "ignore-durable-on-reopen")]
    /\ UNCHANGED <<lanes, term, membership, writes, call, lease, violations, capability, response>>

ReturnRetiredLease ==
    /\ faults.stop = "recovered" /\ lease.retired
    /\ lease' = [lease EXCEPT !.retired = FALSE, !.current = @ /\ Mutant # "reuse-retired-pool", !.returned = lease.current]
    /\ violations' = IF lease.current /\ ~lease'.current THEN violations \cup {"lease"} ELSE violations
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, capability, startup, response>>

RequestBootstrap ==
    /\ ~startup.bootstrap /\ ~startup.active /\ faults.stop # "active"
    /\ startup' = [startup EXCEPT !.bootstrap = TRUE]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, lease, violations, capability, response>>

WakeForBootstrap ==
    /\ startup.bootstrap /\ ~startup.active /\ faults.stop # "active"
    /\ Mutant # "bootstrap-needs-tick"
    /\ startup' = [startup EXCEPT !.active = TRUE]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, lease, violations, capability, response>>

PersistFirstAuthority ==
    /\ startup.active /\ ~startup.durable
    /\ startup' = [startup EXCEPT !.durable = TRUE]
    /\ UNCHANGED <<faults, lanes, term, membership, writes, call, lease, violations, capability, response>>

SharedFaults == CrashLeader \/ RestartLeader \/ PartitionFollower \/ HealFollower \/ ElectNextLeader
Writes == \E c \in Clients : Admit(c) \/ AppendLocal(c) \/ SendAppend(c) \/ ObserveDurableQuorum(c)
                              \/ ApplyEntry(c) \/ ReplySuccess(c) \/ ReplyTimeout(c)
Handle == BorrowConnection \/ StopHandle \/ ReopenHandle \/ ReturnRetiredLease
Next ==
    \/ SharedFaults
    \/ CASE Profile \in {"fences", "startup"} ->
           \/ AddLearner \/ RemoveLearner \/ ActivateExistingCapability \/ QueuePeerRpc \/ DispatchPeerRpc \/ Handle
           \/ Profile = "startup" /\ (PersistFirstAuthority \/ LaneFault("ingress"))
       [] Profile = "bootstrap" ->
           RequestBootstrap \/ WakeForBootstrap \/ PersistFirstAuthority \/ StopHandle \/ ReopenHandle
       [] OTHER ->
           \/ Writes \/ StopHandle \/ ReopenHandle \/ (\E lane \in {"general", "bulk", "ingress"} : LaneFault(lane))
           \/ Profile = "delivery" /\ (HoldFollowerReply \/ ReplayFollowerReply)

Spec == Init /\ [][Next]_vars

(* Retry/core fairness only. Clients need not remain scheduled to observe a
   response, faults need not heal, and member/snapshot work may stay blocked. *)
LiveSpec == Spec /\ \A c \in Clients :
    WF_vars(AppendLocal(c)) /\ WF_vars(SendAppend(c)) /\
    WF_vars(ObserveDurableQuorum(c)) /\ WF_vars(ApplyEntry(c))

StartupSpec == Spec /\ WF_vars(WakeForBootstrap)

COO010_DispatchIndependentOfPoolLoad ==
    \A c \in Clients : ReadyToSend(c) => ENABLED SendAppend(c)

SCA007_CoreAppliesUnderLoad ==
    (<>[]Transport) => (\A c \in Clients : (writes[c].stage # "idle") ~> (writes[c].stage = "applied"))

FT005_AppliedBeforeSuccess ==
    \A c \in Clients : writes[c].outcome = "success" => writes[c].stage = "applied"

FT008_NoUnavailableAfterHandoff ==
    \A c \in Clients : writes[c].outcome = "unavailable" => ~writes[c].submitted

FT005_NoQuorumFromOldReply == "reply-term" \notin violations

SEC036_AuthenticatedCurrentDispatch ==
    violations \cap {"authentication", "membership", "capability"} = {}

COO003_StaleTermHasNoEffect == "term" \notin violations
FT004_NoEffectFromStoppedHandle == "epoch" \notin violations
FT004_RetiredLeaseIsolated == "lease" \notin violations
SEC036_NoUnauthorizedWake == "unauthorized-wake" \notin violations
REC007_AdmissibleContactWakesCore == startup.heldContact => startup.active
REC007_ResumeDurableCore == faults.stop = "recovered" /\ startup.durable => startup.active
REC007_BootstrapWakesCore == (<>[](faults.stop # "active")) => (startup.bootstrap ~> startup.active)

OverlapDuringOutstandingWrites ==
    /\ faults.crash = "active" /\ faults.partition = "active"
    /\ \A c \in Clients : writes[c].stage \in {"leader-durable", "in-flight"}

AppliedDuringLaneAndHandleStall ==
    /\ lanes.general = "active" /\ lanes.bulk = "active" /\ faults.stop = "active"
    /\ \A c \in Clients : writes[c].stage = "applied"

BlockedListenerLeavesWorkPending ==
    /\ lanes.ingress = "active" /\ Quorum
    /\ \A c \in Clients : writes[c].stage = "leader-durable" /\ ~ENABLED SendAppend(c)

AmbiguousAfterDurableApply == \E c \in Clients :
    writes[c].outcome = "unknown" /\ writes[c].stage = "applied"

UnsentAndAmbiguousTogether == \E c, d \in Clients :
    writes[c].outcome = "unavailable" /\ writes[d].outcome = "unknown"

QueuedBeforeRemoval == call.state = "queued" /\ call.sender = Learner /\ membership = "removed"
RetiredWhileNewLeaseHeld == faults.stop = "recovered" /\ lease.returned /\ lease.current
DuplicateAfterApply == response.term = term /\ response.replayed /\ writes[c1].stage = "applied"
LateReplyDuringNewAttempt == response.duringNewAttempt /\ writes[c2].submitted
CompatibleLegacyRpcHandled ==
    call.state = "handled" /\ call.kind = "good" /\ call.version = "legacy" /\ RpcFences = {}
FirstLegacyContactWakes == startup.active /\ startup.heldContact /\ ~startup.bootstrap /\ call.version = "legacy"
BootstrapThenReopen == startup.bootstrap /\ startup.active /\ startup.durable /\ faults.stop = "recovered"

NotOverlapDuringOutstandingWrites == ~OverlapDuringOutstandingWrites
NotAppliedDuringLaneAndHandleStall == ~AppliedDuringLaneAndHandleStall
NotBlockedListenerLeavesWorkPending == ~BlockedListenerLeavesWorkPending
NotAmbiguousAfterDurableApply == ~AmbiguousAfterDurableApply
NotUnsentAndAmbiguousTogether == ~UnsentAndAmbiguousTogether
NotQueuedBeforeRemoval == ~QueuedBeforeRemoval
NotRetiredWhileNewLeaseHeld == ~RetiredWhileNewLeaseHeld
NotDuplicateAfterApply == ~DuplicateAfterApply
NotLateReplyDuringNewAttempt == ~LateReplyDuringNewAttempt
NotCompatibleLegacyRpcHandled == ~CompatibleLegacyRpcHandled
NotFirstLegacyContactWakes == ~FirstLegacyContactWakes
NotBootstrapThenReopen == ~BootstrapThenReopen
=============================================================================
