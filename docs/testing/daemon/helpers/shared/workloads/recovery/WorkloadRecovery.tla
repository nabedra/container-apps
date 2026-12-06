--------------------------- MODULE WorkloadRecovery ---------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS Mode, Mutant, Machines, Clients, CrashBudget, PartitionBudget,
          LeaderBudget, SuspicionBudget, FlapBudget, QuorumBudget, FailureBudget,
          ForwardBudget, BackwardBudget
VARIABLES db, runtime, leader, network, used, bad
vars == <<db,runtime,leader,network,used,bad>>
Keys == {"crash","partition","leader","suspicion","flap","quorum","failure","forward","backward"}
StopCommands == {"scale","rollout","drain"}
Stateful == Mode \in {"writer","force"}
Quorum == network.quorum
Connected(m) == m \notin network.cut /\ m \notin runtime.down
Spend(k) == used' = [used EXCEPT ![k] = @+1]
WasLost == used["crash"] > 0 \/ used["partition"] > 0
OtherNodes == Machines \ {db.origin}
Init ==
  /\ \E m \in Machines, c \in Clients :
       db = [origin |-> m, client |-> c, owners |-> {m}, unreachable |-> FALSE,
             requested |-> {}, forced |-> FALSE, failedRecorded |-> FALSE]
  /\ runtime = [running |-> IF Mode="lost" THEN {} ELSE {db.origin}, down |-> {},
                 failed |-> FALSE, known |-> {db.origin}]
  /\ leader = [term |-> 0, hint |-> FALSE, elapsed |-> 0, expires |-> FALSE, valid |-> FALSE, wall |-> 1]
  /\ network = [cut |-> {}, quorum |-> TRUE]
  /\ used = [k \in Keys |-> 0]
  /\ bad = {}
TypeOK ==
  /\ db \in [origin : Machines, client : Clients, owners : SUBSET Machines, unreachable : BOOLEAN,
             requested : SUBSET StopCommands, forced : BOOLEAN, failedRecorded : BOOLEAN]
  /\ runtime \in [running : SUBSET Machines, down : SUBSET Machines, failed : BOOLEAN,
                   known : SUBSET Machines]
  /\ leader \in [term : 0..LeaderBudget, hint : BOOLEAN, elapsed : 0..1,
                  expires : BOOLEAN, valid : BOOLEAN, wall : 0..2]
  /\ network \in [cut : SUBSET Machines, quorum : BOOLEAN]
  /\ used \in [Keys -> Nat]
  /\ bad \subseteq {"early","clock"}

CrashMachine ==
  /\ db.origin \notin runtime.down /\ used["crash"] < CrashBudget
  /\ runtime' = [runtime EXCEPT !.down = @ \cup {db.origin}, !.running = @ \ {db.origin}]
  /\ leader' = [leader EXCEPT !.hint = TRUE]
  /\ Spend("crash")
  /\ UNCHANGED <<db,network,bad>>
RestartMachine ==
  /\ db.origin \in runtime.down /\ Mode # "force"
  /\ runtime' = [runtime EXCEPT !.down = @ \ {db.origin}]
  /\ UNCHANGED <<db,leader,network,used,bad>>
PartitionMachine ==
  /\ db.origin \notin network.cut /\ used["partition"] < PartitionBudget
  /\ network' = [network EXCEPT !.cut = @ \cup {db.origin}]
  /\ leader' = [leader EXCEPT !.hint = TRUE]
  /\ Spend("partition")
  /\ UNCHANGED <<db,runtime,bad>>
HealPartition ==
  /\ network.cut # {}
  /\ network' = [network EXCEPT !.cut = {}]
  /\ UNCHANGED <<db,leader,runtime,used,bad>>
QuorumLoss ==
  /\ Quorum /\ used["quorum"] < QuorumBudget
  /\ network' = [network EXCEPT !.quorum = FALSE]
  /\ Spend("quorum")
  /\ UNCHANGED <<db,leader,runtime,bad>>
RestoreQuorum ==
  /\ ~Quorum
  /\ network' = [network EXCEPT !.quorum = TRUE]
  /\ UNCHANGED <<db,leader,runtime,used,bad>>
FalseSuspicion ==
  /\ ~leader.hint /\ Connected(db.origin) /\ used["suspicion"] < SuspicionBudget
  /\ leader' = [leader EXCEPT !.hint = TRUE]
  /\ Spend("suspicion")
  /\ UNCHANGED <<db,runtime,network,bad>>
ContactFlap ==
  /\ leader.hint /\ used["flap"] < FlapBudget
  /\ leader' = [leader EXCEPT !.hint = FALSE, !.elapsed = 0, !.expires = FALSE, !.valid = FALSE]
  /\ Spend("flap")
  /\ UNCHANGED <<db,runtime,network,bad>>
NoticeStillUnreachable ==
  /\ ~leader.hint /\ ~Connected(db.origin) /\ ~db.unreachable
  /\ leader' = [leader EXCEPT !.hint = TRUE]
  /\ UNCHANGED <<db,runtime,network,used,bad>>
ElectLeader ==
  /\ leader.term < LeaderBudget
  /\ leader' = [leader EXCEPT !.term = @+1,
                  !.elapsed = IF Mutant="inherit_timer" THEN @ ELSE 0,
                  !.expires = IF Mutant="inherit_timer" THEN @ ELSE FALSE,
                  !.valid = FALSE]
  /\ Spend("leader")
  /\ UNCHANGED <<db,runtime,network,bad>>
StepClock(direction) ==
  /\ used[direction] < (IF direction="forward" THEN ForwardBudget ELSE BackwardBudget)
  /\ leader' = [leader EXCEPT !.wall = IF direction="forward" THEN 2 ELSE 0,
                  !.expires = @ \/ (Mutant="wall_clock_unreachable_timer" /\ direction="forward")]
  /\ Spend(direction)
  /\ UNCHANGED <<db,runtime,network,bad>>
TickUnreachableTimer ==
  /\ leader.hint /\ ~leader.valid /\ ~db.unreachable
  /\ leader' = [leader EXCEPT !.elapsed = 1, !.valid = TRUE]
  /\ UNCHANGED <<db,runtime,network,used,bad>>
ExpireUnreachableTimer ==
  /\ leader.hint /\ leader.elapsed = 1 /\ ~leader.expires /\ ~db.unreachable
  /\ leader' = [leader EXCEPT !.expires = TRUE]
  /\ UNCHANGED <<db,runtime,network,used,bad>>
ApplyUnreachable ==
  /\ Quorum /\ leader.expires /\ ~db.unreachable
  /\ db' = [db EXCEPT !.unreachable = TRUE]
  /\ bad' = bad \cup {k \in {"early","clock"} :
       (k="early" /\ ~leader.valid) \/ (k="clock" /\ ~leader.hint)}
  /\ UNCHANGED <<runtime,leader,network,used>>
CommitStop(c,kind) ==
  /\ Mode="writer" /\ Quorum /\ kind \notin db.requested
  /\ (kind="scale") = (c=db.client)
  /\ db' = [db EXCEPT !.requested = @ \cup {kind}]
  /\ UNCHANGED <<runtime,leader,network,used,bad>>
ConfirmRuntimeRemoval ==
  /\ Quorum /\ db.owners = {db.origin} /\ db.requested # {} /\ Connected(db.origin)
  /\ runtime' = [runtime EXCEPT !.running = @ \ {db.origin}, !.known = @ \ {db.origin}]
  /\ db' = [db EXCEPT !.owners = {}]
  /\ UNCHANGED <<leader,network,used,bad>>
ApplyForce(c) ==
  /\ Stateful /\ c # db.client /\ Quorum /\ db.unreachable /\ ~db.forced /\ db.origin \in db.owners
  /\ db.origin \notin runtime.running /\ db.origin \in runtime.down
  /\ db' = [db EXCEPT !.forced = TRUE, !.owners = IF Mutant="force_keeps_allocation" THEN @ ELSE {}]
  /\ UNCHANGED <<runtime,leader,network,used,bad>>
Reallocate(m) ==
  /\ WasLost /\ Quorum /\ m \in OtherNodes /\ m \notin db.owners /\ db.owners \cap OtherNodes = {}
  /\ db.unreachable
  /\ (IF Stateful THEN db.owners = {} \/ Mutant="realloc_stateful" ELSE TRUE)
  /\ Mutant # "reallocate_only_running" \/ db.origin \in runtime.running
  /\ db' = [db EXCEPT !.owners = IF Mutant="realloc_keeps_old_row" THEN @ \cup {m} ELSE {m}]
  /\ UNCHANGED <<runtime,leader,network,used,bad>>
StartFailure ==
  /\ Mode="image" /\ db.owners={db.origin} /\ used["failure"] < FailureBudget
  /\ runtime' = [runtime EXCEPT !.running = @ \ {db.origin}, !.failed = TRUE]
  /\ Spend("failure")
  /\ UNCHANGED <<db,leader,network,bad>>
ApplyFailed(m) ==
  /\ runtime.failed /\ ~db.failedRecorded /\ db.owners = {db.origin}
  /\ Quorum /\ Connected(db.origin)
  /\ IF Mutant = "realloc_on_failed" THEN m \in OtherNodes ELSE m = db.origin
  /\ db' = [db EXCEPT !.failedRecorded = TRUE, !.owners = {m}]
  /\ UNCHANGED <<runtime,leader,network,used,bad>>
ReconcileStart(m) ==
  /\ m \in db.owners /\ m \notin runtime.running /\ Connected(m)
  /\ (Mutant # "no_start_retry" \/ ~runtime.failed)
  /\ runtime' = [runtime EXCEPT !.running = @ \cup {m}, !.known = @ \cup {m}, !.failed = FALSE]
  /\ db' = [db EXCEPT !.failedRecorded = FALSE]
  /\ UNCHANGED <<leader,network,used,bad>>
RemoveStale(m) ==
  /\ Quorum /\ Connected(m) /\ m \in runtime.known \ db.owners /\ Mutant # "keep_unlisted_containers"
  /\ runtime' = [runtime EXCEPT !.running = @ \ {m}, !.known = @ \ {m}]
  /\ UNCHANGED <<db,leader,network,used,bad>>
Next ==
  \/ CrashMachine \/ RestartMachine \/ PartitionMachine \/ HealPartition \/ QuorumLoss \/ RestoreQuorum
  \/ FalseSuspicion \/ ContactFlap \/ NoticeStillUnreachable \/ ElectLeader
  \/ \E direction \in {"forward","backward"} : StepClock(direction)
  \/ TickUnreachableTimer \/ ExpireUnreachableTimer \/ ApplyUnreachable \/ ConfirmRuntimeRemoval
  \/ StartFailure
  \/ \E c \in Clients : ApplyForce(c) \/ \E kind \in StopCommands : CommitStop(c,kind)
  \/ \E m \in Machines : Reallocate(m) \/ ReconcileStart(m) \/ RemoveStale(m) \/ ApplyFailed(m)
Spec == Init /\ [][Next]_vars
ReallocateOne == \E m \in Machines : Reallocate(m)
LiveSpec == Spec /\ WF_vars(NoticeStillUnreachable) /\ WF_vars(TickUnreachableTimer)
                 /\ WF_vars(ExpireUnreachableTimer) /\ WF_vars(ApplyUnreachable) /\ WF_vars(ReallocateOne)
                 /\ (\A m \in Machines : WF_vars(ReconcileStart(m)) /\ WF_vars(RemoveStale(m)))
FT010_FailedStartEventuallyRetried == runtime.failed ~> (db.origin \in runtime.running)
FT011_FailureNeverMovesAllocation == db.owners = {db.origin}
FT018_ReallocateOnlyWhenCommittedUnreachable == "early" \notin bad /\ (db.owners \cap OtherNodes # {} => db.unreachable)
FT019_LostStatelessReallocated ==
  (<>[](db.origin \in runtime.down /\ Quorum)) => ((used["crash"]>0) ~> (runtime.running \cap OtherNodes # {}))
FT020_NoConcurrentStatefulWriter == Cardinality(runtime.running)<=1 /\ Cardinality(db.owners)<=1
FT021_ForcedRemovalFreesOrdinal == (db.forced /\ Quorum) ~> (runtime.running \cap OtherNodes # {})
FT022_SingleOwnerWhilePartitioned == Cardinality(db.owners)<=1
FT023_ClockStepHarmless == bad \cap {"early","clock"} = {}
REC018_StaleCopyEventuallyRemoved ==
  (<>[](Connected(db.origin) /\ Quorum)) => ((db.origin \in runtime.known \ db.owners) ~> (db.origin \notin runtime.known))
=============================================================================
