------------------------------ MODULE Journal ------------------------------
EXTENDS Naturals, FiniteSets, Sequences
CONSTANTS n1, n2, n3, n4, c1, c2, Clients, Nodes, Voters, Learner, Profile, FaultBudget, Mutant
VARIABLE s
vars == <<s>>
Entries == 1..2
ClientOf(c) == IF c = c1 THEN 1 ELSE 2
Commands(i) == IF i = 1 THEN <<1, 0, 2>> ELSE <<3>>
Size(i) == Len(Commands(i))
Value(i) == CASE i = 0 -> 0 [] i = 1 -> 3 [] OTHER -> 6
Faults == {"diskFull", "ioError", "applyCrash", "leaderCrash", "partition", "wipe", "leaderChange", "learnerCrash", "purge", "coreStop"}
Available(f) == s.faults[f] < FaultBudget
Batched == Profile = "apply"
Replicated == Profile = "replicate"
Standby == Profile = "snapshot"

Init ==
    s = [sent |-> 0, prepared |-> [n \in Nodes |-> 0], durable |-> [n \in Nodes |-> 0],
         ack |-> {}, durableAtCommit |-> {}, committed |-> 0, visible |-> [n \in Nodes |-> 0], applied |-> [n \in Nodes |-> 0],
         working |-> [n \in Nodes |-> 0], cursor |-> [n \in Nodes |-> 0],
         down |-> {}, coreDown |-> {}, bridge |-> {}, inaccessible |-> {}, leader |-> n1,
         purged |-> 0, missedStore |-> FALSE, staleService |-> FALSE,
         faults |-> [f \in Faults |-> 0]]

TypeOK ==
    /\ s.sent \in 0..2 /\ s.durable \in [Nodes -> 0..2]
    /\ s.prepared \in [Nodes -> 0..2] /\ s.committed \in 0..2 /\ s.ack \subseteq Entries /\ s.durableAtCommit \subseteq Entries
    /\ s.applied \in [Nodes -> 0..2] /\ s.visible \in [Nodes -> 0..6]
    /\ s.working \in [Nodes -> 0..6] /\ s.cursor \in [Nodes -> 0..3]
    /\ s.down \subseteq Nodes /\ s.coreDown \subseteq Nodes /\ s.bridge \subseteq Nodes
    /\ s.inaccessible \subseteq Nodes /\ s.leader \in Voters /\ s.purged \in 0..2
    /\ s.faults \in [Faults -> 0..FaultBudget]

AvailablePeers == Nodes \ (s.down \cup s.inaccessible \cup s.coreDown)
QuorumAt(i, disk) == 2 * Cardinality({n \in Voters \cap AvailablePeers : disk[n] >= i})
                        > Cardinality(Voters)
Propose(c) ==
    /\ s.leader \in AvailablePeers /\ s.sent + 1 = ClientOf(c)
    /\ s' = [s EXCEPT !.sent = ClientOf(c)]
AppendEntries(n) ==
    /\ n \in AvailablePeers /\ s.prepared[n] < s.sent
    /\ s.prepared[n] >= s.purged
    /\ s' = [s EXCEPT !.prepared[n] = @ + 1]
PersistLog(n) ==
    /\ n \in AvailablePeers \ s.bridge /\ s.durable[n] < s.prepared[n]
    /\ s' = [s EXCEPT !.durable[n] = @ + 1]
Commit(i) ==
    /\ i = s.committed + 1 /\ i <= s.sent /\ s.leader \in AvailablePeers
    /\ QuorumAt(i, IF Mutant = "ack_before_write" THEN s.prepared ELSE s.durable)
    /\ s' = [s EXCEPT !.committed = i,
                !.durableAtCommit = IF QuorumAt(i,s.durable) THEN @ \cup {i} ELSE @]
ReplySuccess(i) ==
    /\ i \in Entries \ s.ack
    /\ IF Mutant = "ack_before_commit" THEN s.prepared[s.leader] >= i ELSE s.committed >= i
    /\ s' = [s EXCEPT !.ack = @ \cup {i}]
ApplyOneCommand(n) ==
    /\ Batched
    /\ n \in AvailablePeers \ s.bridge /\ s.applied[n] < s.committed
    /\ s.durable[n] > s.applied[n]
    /\ LET entry == s.applied[n] + 1
           j == s.cursor[n] + 1
       IN /\ j <= Size(entry)
          /\ LET command == Commands(entry)[j]
                 previous == IF j = 1 THEN s.visible[n] ELSE s.working[n]
                 value == IF command = 0 /\ Mutant = "one_savepoint_for_batch"
                          THEN s.visible[n] ELSE previous + command
             IN s' = [s EXCEPT !.cursor[n] = j, !.working[n] = value,
                         !.visible[n] = IF Mutant = "commit_per_command" THEN value ELSE @]
CommitApplyTransaction(n) ==
    /\ Batched
    /\ n \in AvailablePeers \ s.bridge /\ s.applied[n] < s.committed
    /\ s.cursor[n] = Size(s.applied[n] + 1)
    /\ s' = [s EXCEPT !.visible[n] = s.working[n], !.applied[n] = @ + 1, !.cursor[n] = 0]
ApplyReplicatedEntry(n) ==
    /\ ~Batched /\ n \in AvailablePeers \ s.bridge
    /\ s.applied[n] < s.committed /\ s.applied[n] < s.durable[n]
    /\ s' = [s EXCEPT !.visible[n] = Value(s.applied[n] + 1), !.applied[n] = @ + 1]
ApplyIOError(n) ==
    /\ Batched /\ n \in AvailablePeers /\ s.cursor[n] > 0 /\ Available("ioError")
    /\ s' = [s EXCEPT !.faults["ioError"] = @ + 1,
                !.coreDown = IF Mutant = "storage_error_as_command_rejection" THEN @ ELSE @ \cup {n},
                !.missedStore = @ \/ Mutant = "storage_error_as_command_rejection",
                !.working[n] = IF Mutant = "storage_error_as_command_rejection" THEN s.visible[n] ELSE 0,
                !.cursor[n] = IF Mutant = "storage_error_as_command_rejection" THEN @ ELSE 0]
Crash(n,f) ==
    /\ n \in Nodes \ s.down /\ Available(f)
    /\ CASE f = "applyCrash" -> Batched /\ s.cursor[n] > 0 /\ n \in Voters
         [] f = "leaderCrash" -> Replicated /\ n = s.leader
         [] f = "learnerCrash" -> Standby /\ n = Learner
    /\ s' = [s EXCEPT !.faults[f] = @ + 1, !.down = @ \cup {n},
                !.prepared[n] = s.durable[n], !.working[n] = 0, !.cursor[n] = 0]
StopCore(n) ==
    /\ Batched /\ n \in AvailablePeers /\ Available("coreStop")
    /\ s' = [s EXCEPT !.coreDown = @ \cup {n}, !.working[n] = 0, !.cursor[n] = 0,
                !.faults["coreStop"] = @ + 1]
DiskFull(n) ==
    /\ Replicated /\ n \in AvailablePeers /\ Available("diskFull")
    /\ s' = [s EXCEPT !.bridge = @ \cup {n}, !.faults["diskFull"] = @ + 1,
                !.working[n] = 0, !.cursor[n] = 0]
Restart(n) ==
    /\ n \in s.down \cup s.coreDown \cup s.bridge
    /\ s' = [s EXCEPT !.down = @ \ {n}, !.coreDown = @ \ {n}, !.bridge = @ \ {n}]
Partition(n) ==
    /\ Replicated /\ n \in Voters /\ Available("partition")
    /\ s' = [s EXCEPT !.inaccessible = {n}, !.faults["partition"] = @ + 1]
Heal ==
    /\ s.inaccessible # {} /\ s' = [s EXCEPT !.inaccessible = {}]
WipeVoter(n) ==
    /\ Replicated /\ n \in Voters \ {s.leader} /\ Available("wipe")
    /\ s' = [s EXCEPT !.durable[n] = 0, !.prepared[n] = 0, !.applied[n] = 0, !.visible[n] = 0,
                !.cursor[n] = 0, !.working[n] = 0, !.faults["wipe"] = @ + 1]
ElectNewLeader(n) ==
    /\ Replicated /\ n \in (Voters \ {s.leader}) \cap AvailablePeers
    /\ Available("leaderChange") /\ s.durable[n] >= s.committed /\ n \notin s.bridge
    /\ 2 * Cardinality({v \in (Voters \cap AvailablePeers) \ s.bridge : s.durable[v] >= s.committed})
          > Cardinality(Voters)
    /\ s' = [s EXCEPT !.leader = n, !.faults["leaderChange"] = @ + 1]
ViewPoll(n) ==
    /\ n \in Nodes \ s.down
    /\ n \in s.coreDown => Mutant = "serve_after_core_stop"
    /\ s' = [s EXCEPT !.staleService = @ \/ n \in s.coreDown]
PurgeLog ==
    /\ Standby /\ s.applied[s.leader] > s.purged /\ Available("purge")
    /\ s' = [s EXCEPT !.purged = s.applied[s.leader], !.faults["purge"] = @ + 1]
InstallSnapshot(n) ==
    /\ Standby /\ n = Learner /\ n \in AvailablePeers /\ s.prepared[n] < s.purged
    /\ Mutant # "no_snapshot_to_lagging"
    /\ s' = [s EXCEPT !.prepared[n] = s.purged, !.durable[n] = s.purged,
                !.visible[n] = Value(s.purged), !.applied[n] = s.purged, !.cursor[n] = 0]
Next ==
    \/ \E c \in Clients : Propose(c)
    \/ \E i \in Entries : Commit(i) \/ ReplySuccess(i)
    \/ \E n \in Nodes : AppendEntries(n) \/ PersistLog(n) \/ ApplyOneCommand(n)
         \/ CommitApplyTransaction(n) \/ ApplyIOError(n) \/ ApplyReplicatedEntry(n)
         \/ (\E f \in {"applyCrash", "leaderCrash", "learnerCrash"} : Crash(n,f))
         \/ StopCore(n) \/ DiskFull(n) \/ Restart(n) \/ Partition(n) \/ WipeVoter(n)
         \/ ElectNewLeader(n) \/ ViewPoll(n) \/ InstallSnapshot(n)
    \/ Heal \/ PurgeLog \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars
LiveSpec == Spec /\ WF_vars(Restart(Learner))
                 /\ WF_vars(InstallSnapshot(Learner)) /\ WF_vars(AppendEntries(Learner))
                 /\ WF_vars(PersistLog(Learner)) /\ WF_vars(ApplyReplicatedEntry(Learner))

COO008_BatchEqualsSequence == \A n \in Nodes : s.visible[n] = Value(s.applied[n])
COO009_EntryAtomic ==
    /\ COO008_BatchEqualsSequence
    /\ ~s.missedStore
REC006_ApplyAtEntryBoundary ==
    \A n \in Voters : n \notin AvailablePeers => s.visible[n] = Value(s.applied[n])
FT004_DeadCoreServesNothing == ~s.staleService
FT005_NoAckWithoutPersist == s.ack \subseteq s.durableAtCommit
REC005_NoAckedWriteLost ==
    \A i \in s.ack : i <= s.committed /\ \E n \in Voters : s.durable[n] >= i
REC007_StandbyCatchesUp ==
    \A i \in Entries : (i <= s.committed /\ i > s.applied[Learner]) ~> i <= s.applied[Learner]
=============================================================================
