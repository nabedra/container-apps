--------------------------- MODULE CapacityReissue ---------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS Nodes, Clients, MaxLeaderChanges, MaxProvisionerFailures, Mutant
VARIABLES leader, former, changeCount, failureCount, demand, phase, latest, spent

vars == <<leader,former,changeCount,failureCount,demand,phase,latest,spent>>
NoLeader == "none"
Phases == {"none","requested","acknowledged","failed","expired","fulfilled"}

TypeOK ==
    /\ leader \in Nodes \cup {NoLeader} /\ former \in Nodes
    /\ changeCount \in 0..MaxLeaderChanges /\ failureCount \in 0..MaxProvisionerFailures
    /\ demand \subseteq Clients /\ phase \in [Clients -> Phases]
    /\ latest \in [Clients -> {0,1}] /\ spent \in [Clients -> 0..2]

Init ==
    /\ leader \in Nodes /\ former = leader /\ changeCount = 0 /\ failureCount = 0
    /\ demand = Clients /\ phase = [c \in Clients |-> "none"]
    /\ latest = [c \in Clients |-> 0] /\ spent = [c \in Clients |-> 0]

Outstanding(c) == phase[c] \in {"requested","acknowledged"}
Obligation(c) == c \in demand /\ phase[c] \in {"failed","expired"}
Coverage(c) == Outstanding(c) \/ (Mutant = "failed_request_still_covers" /\ Obligation(c))

\* Only the current request per shortage influences this protocol projection.
\* A fresh request changes its relative identity; obsolete ids cannot acknowledge,
\* fail or reserve capacity for a newer request. The independent capacity safety
\* model checks these operations with named concrete IDs and delayed duplicates.
CapacityPass(c) ==
    /\ leader # NoLeader /\ c \in demand /\ ~Coverage(c)
    /\ phase' = [phase EXCEPT ![c] = "requested"]
    /\ latest' = [latest EXCEPT ![c] = 1-@]
    /\ UNCHANGED <<leader,former,changeCount,failureCount,demand,spent>>

ProvisionerAck(c) ==
    /\ phase[c] = "requested"
    /\ phase' = [phase EXCEPT ![c] = "acknowledged"]
    /\ UNCHANGED <<leader,former,changeCount,failureCount,demand,latest,spent>>

ProvisionerFail(c) ==
    /\ Outstanding(c) /\ failureCount < MaxProvisionerFailures
    /\ failureCount' = failureCount+1
    /\ phase' = [phase EXCEPT ![c] = "failed"]
    /\ spent' = [spent EXCEPT ![c] = IF @ < 2 THEN @+1 ELSE @]
    /\ UNCHANGED <<leader,former,changeCount,demand,latest>>

ExpireRequest(c) ==
    /\ Outstanding(c) /\ leader # NoLeader
    /\ phase' = [phase EXCEPT ![c] = "expired"]
    /\ spent' = [spent EXCEPT ![c] = IF @ < 2 THEN @+1 ELSE @]
    /\ UNCHANGED <<leader,former,changeCount,failureCount,demand,latest>>

ProvisionerJoin(c) ==
    /\ Outstanding(c)
    /\ phase' = [phase EXCEPT ![c] = "fulfilled"]
    /\ demand' = demand \ {c}
    /\ UNCHANGED <<leader,former,changeCount,failureCount,latest,spent>>

ClientScaleDown(c) ==
    /\ c \in demand /\ demand' = demand \ {c}
    /\ UNCHANGED <<leader,former,changeCount,failureCount,phase,latest,spent>>

LeaderChange ==
    /\ leader # NoLeader /\ changeCount < MaxLeaderChanges
    /\ former' = leader /\ leader' = NoLeader /\ changeCount' = changeCount+1
    /\ UNCHANGED <<failureCount,demand,phase,latest,spent>>

Elect ==
    /\ leader = NoLeader /\ leader' \in Nodes \ {former}
    /\ UNCHANGED <<former,changeCount,failureCount,demand,phase,latest,spent>>

Next ==
    \/ \E c \in Clients : CapacityPass(c) \/ ProvisionerAck(c) \/ ProvisionerFail(c)
                           \/ ExpireRequest(c) \/ ProvisionerJoin(c) \/ ClientScaleDown(c)
    \/ LeaderChange \/ Elect \/ UNCHANGED vars

Spec ==
    /\ Init /\ [][Next]_vars
    /\ WF_vars(Elect)
    /\ \A c \in Clients : WF_vars(CapacityPass(c)) /\ WF_vars(ExpireRequest(c))

FT035_ShortageEventuallyReissued ==
    \A c \in Clients, id \in {0,1} :
        (Obligation(c) /\ latest[c] = id) ~> (latest[c] # id \/ c \notin demand)

ReissueBeyondConcreteIds ==
    \E c \in Clients : spent[c] = 2 /\ Outstanding(c) /\ changeCount = 1 /\ failureCount = 1
NotReissueBeyondConcreteIds == ~ReissueBeyondConcreteIds
=============================================================================
