------------------------ MODULE JobMountObservations ------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, Mutant
VARIABLES capability, active, leader, attempt, jobs, receipts, audit, faults

vars == <<capability, active, leader, attempt, jobs, receipts, audit, faults>>
Attempts == 1..2
FirstNode == CHOOSE node \in Nodes : \A m \in Nodes : node <= m
Job == [mount |-> FALSE, terminal |-> FALSE, removed |-> FALSE]
Mounts == [attempt : Attempts, effect : {"attach", "detach"}]
Receipt(n, effect) == [attempt |-> n, effect |-> effect]

Init ==
    /\ capability = Nodes \ {FirstNode} /\ active = FALSE /\ leader = FirstNode /\ attempt = 1
    /\ jobs = [n \in Attempts |-> Job]
    /\ receipts = {}
    /\ audit = [attached |-> {}, detached |-> {}, wrong |-> FALSE, missing |-> FALSE,
                  unconfirmed |-> FALSE, late |-> FALSE]
    /\ faults = [loss |-> FALSE, lostAck |-> FALSE, leader |-> FALSE]

Upgrade(node) ==
    /\ node \notin capability
    /\ capability' = capability \cup {node}
    /\ UNCHANGED <<active, leader, attempt, jobs, receipts, audit, faults>>

Activate ==
    /\ capability = Nodes /\ ~active /\ active' = TRUE
    /\ UNCHANGED <<capability, leader, attempt, jobs, receipts, audit, faults>>

WorkerStartsMountedJob ==
    /\ active /\ ~jobs[attempt].terminal /\ ~jobs[attempt].mount
    /\ jobs' = [jobs EXCEPT ![attempt].mount = TRUE]
    /\ UNCHANGED <<capability, active, leader, attempt, receipts, audit, faults>>

PersistMountObservation(n) ==
    /\ n <= attempt /\ jobs[n].mount
    /\ receipts' = receipts \cup {Receipt(n, "attach")}
    /\ UNCHANGED <<capability, active, leader, attempt, jobs, audit, faults>>

CommitTerminal(client) ==
    /\ client \in Clients /\ active /\ ~jobs[attempt].terminal
    /\ jobs' = [jobs EXCEPT ![attempt].terminal = TRUE]
    /\ UNCHANGED <<capability, active, leader, attempt, receipts, audit, faults>>

RetryJob ==
    /\ attempt = 1 /\ jobs[1].terminal /\ attempt' = 2
    /\ UNCHANGED <<capability, active, leader, jobs, receipts, audit, faults>>

ConfirmContainerRemoved(n) ==
    /\ n \in audit.attached /\ jobs[n].terminal /\ ~jobs[n].removed
    /\ jobs' = [jobs EXCEPT ![n].removed = TRUE]
    /\ receipts' = receipts \cup {Receipt(n, "detach")}
    /\ UNCHANGED <<capability, active, leader, attempt, audit, faults>>

SubmitMountObservation(client, receipt, dropAck) ==
    /\ client \in Clients /\ active /\ receipt \in receipts
    /\ (~dropAck \/ ~faults.lostAck)
    /\ LET n == receipt.attempt
           attach == receipt.effect = "attach"
           proved == IF attach THEN jobs[n].mount ELSE jobs[n].removed /\ n \in audit.attached
           authorized == proved /\ n <= attempt
           publish == authorized /\ (~attach \/ Mutant # "drop_job_mount")
                     /\ (~jobs[n].terminal \/ ~attach \/ Mutant # "drop_mount_on_terminal")
           subject == IF Mutant = "attach_to_latest_attempt" THEN attempt ELSE n
       IN /\ audit' = [audit EXCEPT
                  !.attached = IF publish /\ attach THEN @ \cup {subject} ELSE @,
                  !.detached = IF publish /\ ~attach THEN @ \cup {subject} ELSE @,
                  !.wrong = @ \/ (publish /\ subject # n),
                  !.missing = @ \/ (authorized /\ ~publish),
                  !.late = @ \/ (publish /\ attach /\ n < attempt /\ faults.leader)]
          /\ receipts' = IF dropAck THEN receipts ELSE receipts \ {receipt}
    /\ faults' = [faults EXCEPT !.lostAck = @ \/ dropAck]
    /\ UNCHANGED <<capability, active, leader, attempt, jobs>>

CommitWorkerLost ==
    /\ active /\ ~faults.loss
    /\ faults' = [faults EXCEPT !.loss = TRUE]
    /\ audit' = [audit EXCEPT !.unconfirmed = @ \/
         (Mutant = "loss_means_detach" /\ attempt \in audit.attached /\ ~jobs[attempt].removed)]
    /\ UNCHANGED <<capability, active, leader, attempt, jobs, receipts>>

ChangeLeader ==
    /\ active /\ ~faults.leader /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = TRUE]
    /\ UNCHANGED <<capability, active, attempt, jobs, receipts, audit>>

Next ==
    \/ \E node \in Nodes : Upgrade(node)
    \/ Activate
    \/ WorkerStartsMountedJob
    \/ \E n \in Attempts : PersistMountObservation(n) \/ ConfirmContainerRemoved(n)
    \/ \E client \in Clients : CommitTerminal(client)
    \/ RetryJob
    \/ \E client \in Clients, receipt \in receipts, dropAck \in BOOLEAN :
          SubmitMountObservation(client, receipt, dropAck)
    \/ CommitWorkerLost
    \/ ChangeLeader

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ capability \subseteq Nodes /\ active \in BOOLEAN /\ leader \in Nodes
    /\ attempt \in Attempts /\ jobs \in [Attempts -> [mount : BOOLEAN, terminal : BOOLEAN, removed : BOOLEAN]]
    /\ receipts \subseteq Mounts
    /\ audit \in [attached : SUBSET Attempts, detached : SUBSET Attempts, wrong : BOOLEAN,
                  missing : BOOLEAN, unconfirmed : BOOLEAN, late : BOOLEAN]
    /\ faults \in [loss : BOOLEAN, lostAck : BOOLEAN, leader : BOOLEAN]

COR104_ConfirmedJobMountsRecorded == ~audit.missing
COR104_JobMountAttemptPreserved == ~audit.wrong
COR104_JobDetachRequiresRemoval == ~audit.unconfirmed
LateJobMountRecorded == audit.late
NotLateJobMountRecorded == ~LateJobMountRecorded
=============================================================================
