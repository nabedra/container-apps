------------------------------- MODULE Jobs -------------------------------
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Nodes, Clients, Retries, MaxPartitions, MaxTimeouts, MaxLostStarts, Mutant
VARIABLES history, owner, proposal, status, runtime, partition, partitions, timeouts, lostStarts, replies, endPending

vars == <<history,owner,proposal,status,runtime,partition,partitions,timeouts,lostStarts,replies,endPending>>
States == {"new","allocated","running","unknown","failed","ok"}
NoNode == "none"
HistoryBound == 2 + Retries
JobAttempt == [id:1..HistoryBound, node:Nodes]

TypeOK ==
    /\ history \in [Clients -> Seq(1..HistoryBound)]
    /\ owner \in [Clients -> Nodes \cup {NoNode}]
    /\ proposal \in [Clients -> SUBSET JobAttempt]
    /\ status \in [Clients -> States]
    /\ runtime \in [Clients -> {"none","alive","failed","ok"}]
    /\ replies \subseteq Clients /\ endPending \subseteq Clients
    /\ partition \in Nodes \cup {NoNode}
    /\ partitions \in 0..MaxPartitions /\ timeouts \in 0..MaxTimeouts /\ lostStarts \in 0..MaxLostStarts

Init ==
    /\ owner = [c \in Clients |-> NoNode]
    /\ history = [c \in Clients |-> <<>>]
    /\ proposal = [c \in Clients |-> {}]
    /\ status = [c \in Clients |-> "new"]
    /\ runtime = [c \in Clients |-> "none"]
    /\ replies = {} /\ endPending = {}
    /\ partition = NoNode /\ partitions = 0 /\ timeouts = 0 /\ lostStarts = 0

Count(c) == Len(history[c])
Node(c) == owner[c]
HasRow(c) == status[c] \in {"allocated","running","unknown"}
Retryable(c) == status[c] \in {"new","failed"}

ProposeAttempt(c,m) ==
    /\ Count(c) < HistoryBound /\ Retryable(c) /\ m # partition
    /\ proposal[c] = {}
    /\ proposal' = [proposal EXCEPT ![c] = {[id |-> Count(c)+1,node |-> m]}]
    /\ UNCHANGED <<history,owner,status,runtime,partition,partitions,timeouts,lostStarts,replies,endPending>>

CommitAttempt(c,p) ==
    /\ p \in proposal[c]
    /\ proposal' = [proposal EXCEPT ![c] = @ \ {p}]
    /\ IF /\ Count(c) < HistoryBound
          /\ IF Mutant = "attempt_id_unchecked" THEN HasRow(c) \/ Retryable(c)
             ELSE Retryable(c) /\ p.id = Count(c)+1
          /\ Count(c) < 1+Retries \/ Mutant = "retry_off_by_one"
          /\ p.node # partition
       THEN /\ history' = [history EXCEPT ![c] = Append(@,p.id)]
            /\ owner' = [owner EXCEPT ![c] = p.node]
            /\ status' = [status EXCEPT ![c] = "allocated"]
            /\ runtime' = [runtime EXCEPT ![c] = "none"]
            /\ replies' = replies \ {c}
       ELSE UNCHANGED <<history,owner,status,runtime,replies>>
    /\ UNCHANGED <<partition,partitions,timeouts,lostStarts,endPending>>

RuntimeStart(c, answerLost) ==
    /\ status[c] = "allocated" /\ Node(c) # partition
    /\ runtime[c] = "none"
    /\ answerLost => lostStarts < MaxLostStarts
    /\ runtime' = [runtime EXCEPT ![c] = "alive"]
    /\ lostStarts' = IF answerLost THEN lostStarts+1 ELSE lostStarts
    /\ replies' = IF answerLost THEN replies ELSE replies \cup {c}
    /\ UNCHANGED <<history,owner,proposal,status,partition,partitions,timeouts,endPending>>

RetryStartReply(c) ==
    /\ status[c] = "allocated" /\ runtime[c] = "alive" /\ Node(c) # partition /\ c \notin replies
    /\ replies' = replies \cup {c}
    /\ proposal' = IF Mutant = "attempt_id_unchecked"
                   THEN [proposal EXCEPT ![c] = @ \cup {[id |-> history[c][Count(c)],node |-> owner[c]]}] ELSE proposal
    /\ UNCHANGED <<history,owner,status,runtime,partition,partitions,timeouts,lostStarts,endPending>>

CommitStart(c) ==
    /\ status[c] = "allocated" /\ c \in replies /\ Node(c) # partition
    /\ status' = [status EXCEPT ![c] = "running"]
    /\ UNCHANGED <<history,owner,proposal,runtime,partition,partitions,timeouts,lostStarts,replies,endPending>>

Partition(m) ==
    /\ partitions < MaxPartitions /\ partition = NoNode
    /\ partition' = m /\ partitions' = partitions+1
    /\ endPending' = endPending \cup {c \in Clients : Node(c) = m /\ HasRow(c)}
    /\ status' = [c \in Clients |-> IF Node(c) = m /\ HasRow(c) THEN "unknown" ELSE status[c]]
    /\ UNCHANGED <<history,owner,proposal,runtime,timeouts,lostStarts,replies>>

Heal ==
    /\ partition # NoNode
    /\ partition' = NoNode
    /\ UNCHANGED <<history,owner,proposal,status,runtime,partitions,timeouts,lostStarts,replies,endPending>>

RuntimeEnd(c,outcome) ==
    /\ HasRow(c) /\ runtime[c] \in {"alive","none"}
    /\ outcome = "failed" \/ runtime[c] = "alive"
    /\ runtime' = [runtime EXCEPT ![c] = outcome]
    /\ UNCHANGED <<history,owner,proposal,status,partition,partitions,timeouts,lostStarts,replies,endPending>>

RecordTimeout(c) ==
    /\ timeouts < MaxTimeouts /\ HasRow(c)
    /\ timeouts' = timeouts+1
    /\ IF Node(c) = partition
       THEN /\ status' = IF Mutant = "timeout_deletes_unreachable_attempt"
                         THEN [status EXCEPT ![c] = "failed"] ELSE status
            /\ UNCHANGED runtime
       ELSE /\ runtime' = [runtime EXCEPT ![c] = IF @ \in {"ok","failed"} THEN @ ELSE "failed"]
            /\ UNCHANGED status
    /\ UNCHANGED <<history,owner,proposal,partition,partitions,lostStarts,replies,endPending>>

RecordAttemptEnd(c) ==
    /\ HasRow(c) /\ Node(c) # partition /\ runtime[c] \in {"ok","failed"}
    /\ endPending' = endPending \ {c}
    /\ status' = [status EXCEPT ![c] = runtime[c]]
    /\ UNCHANGED <<history,owner,proposal,runtime,partition,partitions,timeouts,lostStarts,replies>>

Next ==
    \/ \E m \in Nodes : Partition(m)
    \/ Heal
    \/ \E c \in Clients :
         \/ \E m \in Nodes : ProposeAttempt(c,m)
         \/ \E p \in proposal[c] : CommitAttempt(c,p)
         \/ \E b \in BOOLEAN : RuntimeStart(c,b)
         \/ \E e \in {"ok","failed"} : RuntimeEnd(c,e)
         \/ RetryStartReply(c) \/ CommitStart(c) \/ RecordTimeout(c) \/ RecordAttemptEnd(c)
    \/ UNCHANGED vars

Spec == Init /\ [][Next]_vars

COR093_AttemptIdsDistinct == \A c \in Clients : \A i \in 1..Count(c) : history[c][i] = i
COR093_AttemptsBounded == \A c \in Clients : Count(c) <= 1+Retries
FT029_UnreachableAttemptUnknown ==
    \A c \in endPending : status[c] = "unknown" /\ HasRow(c)

LostStartRecovered == lostStarts > 0 /\ \E c \in Clients : status[c] = "running"
NotLostStartRecovered == ~LostStartRecovered
=============================================================================
