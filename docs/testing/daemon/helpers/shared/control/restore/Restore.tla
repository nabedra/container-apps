------------------------------ MODULE Restore ------------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS oldLeader, lostVoterA, lostVoterB, oldMember, fresh, writer, operator, Nodes, Clients,
          FaultBudget, Mutant
VARIABLE s
vars == <<s>>
OldVoters == {oldLeader,lostVoterA,lostVoterB}
OldNodes == OldVoters \cup {oldMember}
Faults == {"quorumLoss", "restore", "damagedBackup", "forcedRemoval", "diskFull"}
Available(f) == s.faults[f] < FaultBudget

Init ==
    s = [logIndex |-> 1, dbIndex |-> 1, inTransaction |-> FALSE, backupIndex |-> 0, backupLogIndex |-> 0, diskBlocked |-> FALSE,
         fileKind |-> "missing", epoch |-> 1, voters |-> OldVoters, alive |-> OldNodes,
         enrolled |-> OldNodes, reachable |-> OldNodes, removed |-> {}, electionVotes |-> {},
         cachedEpoch |-> [n \in Nodes |-> 1], acceptedOld |-> {}, rejectedOld |-> {},
         serving |-> FALSE, timeout |-> FALSE, oldContainer |-> TRUE, newContainer |-> FALSE,
         statelessOwner |-> oldMember, ready |-> FALSE, reassigned |-> FALSE,
         restoredFrom |-> 0, faults |-> [f \in Faults |-> 0]]

TypeOK ==
    /\ s.logIndex \in 1..3 /\ s.dbIndex \in 1..3 /\ s.backupIndex \in 0..3 /\ s.restoredFrom \in 0..3
    /\ s.epoch \in 1..2 /\ s.fileKind \in {"missing","valid","damaged"}
    /\ s.backupLogIndex \in 0..3 /\ s.diskBlocked \in BOOLEAN
    /\ s.inTransaction \in BOOLEAN /\ s.voters \subseteq Nodes /\ s.alive \subseteq Nodes
    /\ s.enrolled \subseteq Nodes /\ s.reachable \subseteq Nodes /\ s.removed \subseteq Nodes
    /\ s.electionVotes \subseteq Nodes /\ s.cachedEpoch \in [Nodes -> 1..2]
    /\ s.acceptedOld \subseteq {"vote","append","view"} /\ s.rejectedOld \subseteq {"vote","append","view"}
    /\ s.statelessOwner \in Nodes /\ s.ready \in BOOLEAN /\ s.reassigned \in BOOLEAN
    /\ s.serving \in BOOLEAN /\ s.timeout \in BOOLEAN /\ s.oldContainer \in BOOLEAN /\ s.newContainer \in BOOLEAN
    /\ s.faults \in [Faults -> 0..FaultBudget]

CommitWrite(c) ==
    /\ c = writer /\ s.logIndex < 3
    /\ IF s.epoch = 1 THEN Cardinality(s.alive \cap s.voters) >= 2 ELSE s.serving
    /\ s' = [s EXCEPT !.logIndex = @ + 1]
BeginApply ==
    /\ ~s.inTransaction /\ ~s.diskBlocked /\ s.dbIndex < s.logIndex
    /\ s' = [s EXCEPT !.inTransaction = TRUE]
ApplyTransaction ==
    /\ s.inTransaction
    /\ s' = [s EXCEPT !.dbIndex = @ + 1, !.inTransaction = FALSE]
Backup(c) ==
    /\ c = operator /\ s.epoch = 1 /\ s.fileKind = "missing"
    /\ s' = [s EXCEPT !.backupIndex = s.dbIndex, !.backupLogIndex = s.logIndex, !.fileKind = "valid"]
DiskFullDuringApply ==
    /\ s.epoch = 1 /\ s.inTransaction /\ Available("diskFull")
    /\ s' = [s EXCEPT !.inTransaction = FALSE, !.diskBlocked = TRUE, !.faults["diskFull"] = @ + 1]
RecoverDisk ==
    /\ s.diskBlocked
    /\ s' = [s EXCEPT !.diskBlocked = FALSE]
CorruptBackup ==
    /\ s.fileKind = "valid" /\ Available("damagedBackup")
    /\ s' = [s EXCEPT !.fileKind = "damaged", !.faults["damagedBackup"] = @ + 1]
LoseVoterQuorum ==
    /\ Available("quorumLoss")
    /\ s' = [s EXCEPT !.alive = @ \ {lostVoterA,lostVoterB},
                       !.inTransaction = FALSE, !.faults["quorumLoss"] = @ + 1]
InitRestore(c) ==
    /\ c = operator /\ Available("restore") /\ s.epoch = 1
    /\ Cardinality(s.alive \cap s.voters) < 2 /\ s.fileKind = "valid"
    /\ s' = [s EXCEPT !.logIndex = s.backupIndex, !.dbIndex = s.backupIndex,
         !.inTransaction = FALSE, !.diskBlocked = FALSE, !.epoch = 2, !.voters = {fresh}, !.enrolled = {fresh},
         !.alive = @ \cup {fresh}, !.cachedEpoch[fresh] = 2, !.restoredFrom = s.backupIndex,
         !.reachable = IF Mutant = "restore_keeps_old_reachable" THEN @ \cup {fresh} ELSE {fresh},
         !.timeout = FALSE, !.faults["restore"] = @ + 1]
ElectRestoredVoter ==
    /\ s.epoch = 2 /\ fresh \in s.voters /\ ~s.serving
    /\ s' = [s EXCEPT !.serving = TRUE]
RescheduleTimeout ==
    /\ s.serving /\ ~s.timeout
    /\ s' = [s EXCEPT !.timeout = TRUE]
AllocateStateless ==
    /\ s.timeout /\ s.statelessOwner \notin s.reachable /\ ~s.reassigned
    /\ s' = [s EXCEPT !.statelessOwner = fresh, !.reassigned = TRUE]
StartStateless ==
    /\ s.statelessOwner = fresh /\ ~s.ready
    /\ s' = [s EXCEPT !.ready = TRUE]
ApplyForceRemove(c,n) ==
    /\ c = operator /\ Available("forcedRemoval") /\ n \in OldNodes
    /\ n \notin s.removed /\ s.serving /\ n \notin s.enrolled
    /\ s' = [s EXCEPT !.removed = @ \cup {n}, !.voters = @ \ {n},
                !.oldContainer = IF n = oldMember THEN FALSE ELSE @,
                !.faults["forcedRemoval"] = @ + 1]
Reenrol(n) ==
    /\ s.serving /\ n \in (OldNodes \cap s.alive) \ (s.enrolled \cup s.removed)
    /\ s' = [s EXCEPT !.enrolled = @ \cup {n}, !.reachable = @ \cup {n},
                !.cachedEpoch[n] = s.epoch, !.oldContainer = IF n = oldMember THEN FALSE ELSE @]
StartStatefulElsewhere ==
    /\ s.serving /\ ~s.newContainer /\ (oldMember \in s.enrolled \cup s.removed) /\ ~s.oldContainer
    /\ s' = [s EXCEPT !.newContainer = TRUE]
HandleConsensus(n, kind) ==
    /\ s.serving /\ n \in (OldVoters \cap s.alive) \ s.enrolled /\ kind \in {"vote","append"}
    /\ IF Mutant = "restore_admits_old_voters"
       THEN s' = [s EXCEPT !.electionVotes = IF kind = "vote" THEN @ \cup {n} ELSE @,
                           !.acceptedOld = @ \cup {kind}]
       ELSE s' = [s EXCEPT !.rejectedOld = @ \cup {kind}]
ApplyPeerView(n) ==
    /\ s.serving /\ n \in OldNodes \cap s.alive
    /\ IF n \in s.enrolled
       THEN s' = [s EXCEPT !.cachedEpoch[n] = s.epoch]
       ELSE s' = [s EXCEPT !.rejectedOld = @ \cup {"view"}]

Next ==
    \/ \E c \in Clients : CommitWrite(c) \/ Backup(c) \/ InitRestore(c)
                     \/ \E n \in Nodes : ApplyForceRemove(c,n)
    \/ \E n \in Nodes : Reenrol(n) \/ ApplyPeerView(n)
                    \/ \E k \in {"vote","append"} : HandleConsensus(n,k)
    \/ BeginApply \/ ApplyTransaction \/ CorruptBackup \/ LoseVoterQuorum
    \/ DiskFullDuringApply \/ RecoverDisk
    \/ ElectRestoredVoter \/ RescheduleTimeout \/ AllocateStateless \/ StartStateless
    \/ StartStatefulElsewhere \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars
LiveSpec == Spec /\ WF_vars(ElectRestoredVoter) /\ WF_vars(RescheduleTimeout)
                 /\ WF_vars(AllocateStateless) /\ WF_vars(StartStateless)
REC027_RestoredClusterRunsWorkloads ==
    (s.epoch = 2 /\ oldMember \notin s.enrolled) ~>
        ((s.serving /\ s.ready /\ s.statelessOwner = fresh) \/ oldMember \in s.enrolled)
REC028_RestoreFencesOldCluster ==
    /\ s.acceptedOld = {} /\ s.electionVotes = {} /\ ~(s.oldContainer /\ s.newContainer)
    /\ \A n \in OldNodes \ s.enrolled : s.cachedEpoch[n] = 1
RestoreToOlderCommittedIndex ==
    s.epoch = 2 /\ s.restoredFrom < s.backupLogIndex /\ s.serving /\ s.ready /\
    s.faults["diskFull"] = 1 /\
    s.faults["quorumLoss"] = 1 /\ s.faults["forcedRemoval"] = 1 /\ {"vote","append","view"} \subseteq s.rejectedOld
NotRestoreToOlderCommittedIndex == ~RestoreToOlderCommittedIndex
=============================================================================
