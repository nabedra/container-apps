------------------------ MODULE WorkerStartOccurrences ------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, Mutant
VARIABLES capability, active, leader, subject, runtime, journal, outbox, audit, faults

vars == <<capability, active, leader, subject, runtime, journal, outbox, audit, faults>>
FirstNode == CHOOSE node \in Nodes : \A other \in Nodes : node <= other
Allocation == 1..2
Occurrences == 1..2
Receipts == [allocation : Allocation, occurrence : Occurrences]
NoIntent == [allocation |-> 0, prior |-> 0]

Init ==
    /\ capability = Nodes \ {FirstNode} /\ active = FALSE /\ leader = FirstNode
    /\ subject = 1 /\ runtime = 0 /\ journal = NoIntent /\ outbox = {}
    /\ audit = [events |-> [r \in Receipts |-> 0], proved |-> {}, missing |-> FALSE,
                  unproved |-> FALSE, stale |-> FALSE, recovered |-> FALSE]
    /\ faults = [lostAck |-> FALSE, workerCrash |-> FALSE, leader |-> FALSE]

Upgrade(node) ==
    /\ node \notin capability
    /\ capability' = capability \cup {node}
    /\ UNCHANGED <<active, leader, subject, runtime, journal, outbox, audit, faults>>

Activate ==
    /\ capability = Nodes /\ ~active /\ active' = TRUE
    /\ UNCHANGED <<capability, leader, subject, runtime, journal, outbox, audit, faults>>

PersistStartIntent ==
    /\ active /\ runtime < 2 /\ journal = NoIntent
    /\ journal' = [allocation |-> subject, prior |-> runtime]
    /\ UNCHANGED <<capability, active, leader, subject, runtime, outbox, audit, faults>>

DockerStart ==
    /\ journal.allocation = subject /\ runtime = journal.prior /\ runtime < 2
    /\ runtime' = runtime + 1
    /\ audit' = [audit EXCEPT
           !.proved = @ \cup {[allocation |-> subject, occurrence |-> runtime + 1]}]
    /\ UNCHANGED <<capability, active, leader, subject, journal, outbox, faults>>

ObserveRuntimeStart ==
    /\ journal.allocation = subject
    /\ (runtime > journal.prior \/ Mutant = "report_before_actual_start")
    /\ LET occurrence == IF runtime > journal.prior THEN runtime ELSE journal.prior + 1
       IN outbox' = outbox \cup {[allocation |-> subject, occurrence |-> occurrence]}
    /\ journal' = NoIntent
    /\ UNCHANGED <<capability, active, leader, subject, runtime, audit, faults>>

ReplaceAllocation ==
    /\ active /\ subject = 1
    /\ subject' = 2 /\ runtime' = 0 /\ journal' = NoIntent
    /\ UNCHANGED <<capability, active, leader, outbox, audit, faults>>

SubmitStartReceipt(client, receipt, dropAck) ==
    /\ client \in Clients /\ active /\ receipt \in outbox
    /\ (~dropAck \/ ~faults.lostAck)
    /\ LET current == receipt.allocation = subject
           proved == receipt \in audit.proved
           first == audit.events[receipt] = 0
           oldAllocationKey == \E old \in Receipts :
               old.allocation = receipt.allocation /\ audit.events[old] > 0
           written == first /\ (current \/ Mutant = "accept_replaced_allocation")
                     /\ (~oldAllocationKey \/ Mutant # "once_per_allocation")
       IN /\ audit' = [audit EXCEPT
                  !.events[receipt] = IF written THEN 1 ELSE @,
                  !.missing = @ \/ (proved /\ current /\ first /\ ~written),
                  !.unproved = @ \/ (written /\ ~proved),
                  !.stale = @ \/ (written /\ ~current),
                  !.recovered = @ \/ (written /\ faults.workerCrash /\ receipt.occurrence = 2)]
          /\ outbox' = IF dropAck THEN outbox ELSE outbox \ {receipt}
    /\ faults' = [faults EXCEPT !.lostAck = @ \/ dropAck]
    /\ UNCHANGED <<capability, active, leader, subject, runtime, journal>>

CrashWorker ==
    /\ ~faults.workerCrash /\ journal.allocation = subject /\ runtime > journal.prior
    /\ faults' = [faults EXCEPT !.workerCrash = TRUE]
    /\ UNCHANGED <<capability, active, leader, subject, runtime, journal, outbox, audit>>

ChangeLeader ==
    /\ active /\ ~faults.leader /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = TRUE]
    /\ UNCHANGED <<capability, active, subject, runtime, journal, outbox, audit>>

Next ==
    \/ \E node \in Nodes : Upgrade(node)
    \/ Activate
    \/ PersistStartIntent
    \/ DockerStart
    \/ ObserveRuntimeStart
    \/ ReplaceAllocation
    \/ \E client \in Clients, receipt \in outbox, dropAck \in BOOLEAN :
          SubmitStartReceipt(client, receipt, dropAck)
    \/ CrashWorker
    \/ ChangeLeader

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ capability \subseteq Nodes /\ active \in BOOLEAN /\ leader \in Nodes
    /\ subject \in Allocation /\ runtime \in 0..2
    /\ journal \in [allocation : 0..2, prior : 0..2]
    /\ outbox \subseteq Receipts
    /\ audit \in [events : [Receipts -> 0..1], proved : SUBSET Receipts, missing : BOOLEAN,
                  unproved : BOOLEAN, stale : BOOLEAN, recovered : BOOLEAN]
    /\ faults \in [lostAck : BOOLEAN, workerCrash : BOOLEAN, leader : BOOLEAN]

COR103_EachConfirmedStartRecorded == ~audit.missing
COR103_StartNeedsRuntimeEvidence == ~audit.unproved
COR103_AllocationIdentityPreserved == ~audit.stale
SameAllocationStartRecovered ==
    /\ audit.recovered
    /\ \E allocation \in Allocation :
          \A occurrence \in Occurrences : audit.events[[allocation |-> allocation, occurrence |-> occurrence]] = 1
NotSameAllocationStartRecovered == ~SameAllocationStartRecovered
=============================================================================
