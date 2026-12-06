------------------------------ MODULE ForwardWatch ------------------------------
EXTENDS Integers, FiniteSets

CONSTANTS v1, v2, v3, c1, c2, Mutant

ASSUME Cardinality({v1, v2, v3}) = 3 /\ c1 # c2

Voters == {v1, v2, v3}
Clients == {c1, c2}
Terms == 1..2
Absent == 0
Steps == {"select", "checkout", "enqueued", "sent", "known", "done"}
Outcomes == {"waiting", "success", "unavailable", "unknown"}

VARIABLES term, stop, partition, observed, requests, staleHandoff
vars == <<term, stop, partition, observed, requests, staleHandoff>>

Live == Voters \ ((IF stop = 1 THEN {v1} ELSE {}) \cup
                 (IF partition = 1 THEN {v3} ELSE {}))
Quorum == Cardinality(Live) >= 2
Leader == IF term = 1 THEN v1 ELSE v2
FreshRequest ==
    [stage |-> "select", chosen |-> Absent, refused |-> Absent,
     possible |-> 0, committed |-> 0, outcome |-> "waiting", inspected |-> FALSE,
     switchedBefore |-> FALSE, switchedAfter |-> FALSE]

TypeOK ==
    /\ term \in Terms /\ stop \in 0..2 /\ partition \in 0..2
    /\ observed \in [Clients -> Terms]
    /\ requests \in [Clients ->
         [stage : Steps, chosen : 0..2, refused : 0..2,
          possible : 0..2, committed : 0..2, outcome : Outcomes, inspected : BOOLEAN,
          switchedBefore : BOOLEAN, switchedAfter : BOOLEAN]]
    /\ staleHandoff \in BOOLEAN

Init ==
    /\ term = 1 /\ stop = 0 /\ partition = 0
    /\ observed = [c \in Clients |-> 1]
    /\ requests = [c \in Clients |-> FreshRequest]
    /\ staleHandoff = FALSE

StopOld ==
    /\ stop = 0 /\ stop' = 1
    /\ UNCHANGED <<term, partition, observed, requests, staleHandoff>>

RestoreOld ==
    /\ stop = 1 /\ stop' = 2
    /\ UNCHANGED <<term, partition, observed, requests, staleHandoff>>

PartitionThird ==
    /\ partition = 0 /\ partition' = 1
    /\ UNCHANGED <<term, stop, observed, requests, staleHandoff>>

RestoreThird ==
    /\ partition = 1 /\ partition' = 2
    /\ UNCHANGED <<term, stop, observed, requests, staleHandoff>>

ElectNext ==
    /\ term = 1 /\ stop # 0 /\ Quorum /\ term' = 2
    /\ UNCHANGED <<stop, partition, observed, requests, staleHandoff>>

ObserveNewLeader(c) ==
    LET r == requests[c] IN
    /\ observed[c] < term
    /\ observed' = [observed EXCEPT ![c] = term]
    /\ requests' = IF r.stage \in {"enqueued", "sent", "known"}
                   THEN [requests EXCEPT ![c].switchedAfter = TRUE] ELSE requests
    /\ UNCHANGED <<term, stop, partition, staleHandoff>>

BeginCheckout(c) ==
    LET r == requests[c] IN
    /\ r.stage = "select" /\ observed[c] # r.refused
    /\ requests' = [requests EXCEPT ![c].stage = "checkout", ![c].chosen = observed[c]]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

ChangeBeforeSend(c) ==
    LET r == requests[c] IN
    /\ r.chosen # observed[c]
    /\ (r.stage = "checkout" \/ (Mutant = "retry-after-handoff" /\ r.stage = "sent"
                                  /\ r.possible = 1 /\ r.switchedAfter))
    /\ requests' = [requests EXCEPT ![c].stage = "select",
                     ![c].switchedBefore = (@ \/ (r.stage = "checkout"))]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

(* Hyper may enqueue synchronously, then later return the original message with proof
   no bytes were written. While that proof is absent the handoff is possible. *)
TrySendRequest(c) ==
    LET r == requests[c] IN
    /\ r.stage = "checkout" /\ r.possible < 2
    /\ (r.chosen = observed[c] \/ Mutant = "stale-checkout")
    /\ requests' = [requests EXCEPT ![c].stage = "enqueued", ![c].possible = @ + 1]
    /\ staleHandoff' = (staleHandoff \/ (r.chosen # observed[c]))
    /\ UNCHANGED <<term, stop, partition, observed>>

ReturnOriginalRequest(c) ==
    LET r == requests[c] IN
    /\ r.stage = "enqueued"
    /\ requests' = [requests EXCEPT ![c].stage = "select", ![c].possible = @ - 1]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

WriteBytes(c) ==
    /\ requests[c].stage = "enqueued"
    /\ requests' = [requests EXCEPT ![c].stage = "sent"]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

(* A trusted `not the leader` reply proves that this attempt did not propose. *)
ReplyNotLeader(c) ==
    LET r == requests[c] IN
    /\ r.stage = "sent" /\ r.chosen # term /\ r.committed = 0
    /\ requests' = [requests EXCEPT ![c].stage = "select",
                     ![c].refused = r.chosen, ![c].possible = @ - 1]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

(* The original transmission may remain in flight across leader change and an unknown
   response. The mutant may transmit a second copy, so both can affect the outcome. *)
Commit(c) ==
    LET r == requests[c] IN
    /\ Quorum /\ Leader \in Live /\ r.committed < r.possible
    /\ (r.stage \in {"sent", "done"} \/ (Mutant = "retry-after-handoff" /\ r.possible = 2))
    /\ requests' = [requests EXCEPT ![c].committed = @ + 1]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

ReceiveCommittedAnswer(c) ==
    /\ requests[c].stage = "sent" /\ requests[c].committed > 0
    /\ requests' = [requests EXCEPT ![c].stage = "known", ![c].inspected = TRUE]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

ReplySuccess(c) ==
    LET r == requests[c] IN
    /\ r.stage = "known"
    /\ requests' = [requests EXCEPT ![c].stage = "done", ![c].outcome =
          IF Mutant = "drop-known-completion" /\ r.switchedAfter THEN "unknown" ELSE "success"]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

ReplyTimeout(c) ==
    LET r == requests[c] IN
    /\ r.stage \in {"select", "checkout", "enqueued", "sent"}
    /\ requests' = [requests EXCEPT ![c].stage = "done", ![c].outcome =
          IF (r.stage = "select" /\ r.possible = 0) \/
             (Mutant = "cancel-as-unsent-after-handoff" /\ r.switchedAfter)
          THEN "unavailable" ELSE "unknown"]
    /\ UNCHANGED <<term, stop, partition, observed, staleHandoff>>

Next ==
    \/ StopOld \/ RestoreOld \/ PartitionThird \/ RestoreThird \/ ElectNext
    \/ \E c \in Clients : ObserveNewLeader(c) \/ BeginCheckout(c) \/ ChangeBeforeSend(c)
       \/ TrySendRequest(c) \/ ReturnOriginalRequest(c) \/ WriteBytes(c) \/ ReplyNotLeader(c)
       \/ Commit(c) \/ ReceiveCommittedAnswer(c) \/ ReplySuccess(c) \/ ReplyTimeout(c)

Spec == Init /\ [][Next]_vars

ForwardUsesObservedLeader == ~staleHandoff
COO004_NoDuplicatePossibleSubmission == \A c \in Clients : requests[c].possible <= 1
FT008_UnavailableMeansNotCommitted ==
    \A c \in Clients : requests[c].outcome = "unavailable" => requests[c].possible = 0
ForwardKeepsKnownCompletion ==
    \A c \in Clients : requests[c].inspected => requests[c].outcome \in {"waiting", "success"}

WatchBeforeHandoff ==
    \E c \in Clients : requests[c].switchedBefore /\ requests[c].outcome = "success"
WatchAfterHandoff ==
    \E c \in Clients : requests[c].switchedAfter /\ requests[c].outcome = "success"
WatchAfterHandoffLost ==
    \E c \in Clients : requests[c].switchedAfter /\ requests[c].committed = 1
       /\ requests[c].outcome = "unknown"
UnchangedCheckoutTimeout ==
    \E c \in Clients : requests[c].chosen = observed[c] /\ requests[c].possible = 0
       /\ requests[c].outcome = "unknown"

NotWatchBeforeHandoff == ~WatchBeforeHandoff
NotWatchAfterHandoff == ~WatchAfterHandoff
NotWatchAfterHandoffLost == ~WatchAfterHandoffLost
NotUnchangedCheckoutTimeout == ~UnchangedCheckoutTimeout

================================================================================
