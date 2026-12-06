--------------------------- MODULE WorkloadPlacement ---------------------------
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS Mode, Mutant, Machines, Clients, LeaderBudget, DelayBudget, DuplicateBudget,
          SuspicionBudget, QuorumBudget, CrashBudget, StartFailureBudget, CordonBudget

Rows == [node : Machines, uid : 1..6, stopping : BOOLEAN]
Pods == {"web", "worker"}
PodInstances == [web |-> 1..2, worker |-> 3..5]
Items == IF Mode = "app" THEN UNION {PodInstances[p] : p \in Pods} ELSE 1..3
Phases == {"Active", "Cordoned", "Draining", "Leaving", "Unreachable", "Registered", "Removed"}
None == [item |-> 0, node |-> 0, epoch |-> 0]
Proposal == [item : Items, node : Machines, epoch : 1..2]
VARIABLES db, leader, channel, runtime, used, bad
vars == <<db, leader, channel, runtime, used, bad>>
\* Reservation and deletion use indistinguishable host and client names.
PlacementSymmetry ==
    {[x \in Machines \cup Clients |-> IF x \in Machines THEN hosts[x] ELSE queues[x]] :
        hosts \in Permutations(Machines), queues \in Permutations(Clients)}
Keys == {"leader", "delay", "dup", "suspect", "quorum", "crash", "start", "cordon"}
NoReceipt == [item |-> 0, uid |-> 0, epoch |-> 0]
Receipt == [item : Items, uid : 1..6, epoch : 1..2]
ReleasePaths == {"scale", "delete", "rollback", "job_done", "failed_delete", "drain", "unreachable", "force"}
Load(rows, m) == Cardinality({x \in rows : x.node = m})
Has(i) == db.rows[i] # {}
Want(i) == db.exists /\ i <= db.replicas
Active(i) == \E row \in db.rows[i] : ~row.stopping
Capacity == CASE Mode = "quota" -> 4 [] Mode \in {"isolation","app"} -> 2 [] OTHER -> 1
Quota == 2
AllRows == UNION {db.rows[i] : i \in Items}
Isolated(i, j) == IF i = 1 \/ j = 1 THEN i # j ELSE (i = 2 \/ j = 2) /\ i # j
IsolationOK(i, m) == \A j \in Items : Isolated(i,j) => Load(db.rows[j],m) = 0
Fresh(i,m) == /\ db.phase[m] = "Active"
              /\ Load(AllRows,m) < Capacity
              /\ (Mode = "isolation" => IsolationOK(i,m))
              /\ (Mode = "quota" => Cardinality(AllRows) < Quota)
\* The ordinal check uses one healthy home per ordinal. Node-capacity races are
\* exercised by capacity mode. Two clients can still queue the same ordinal.
OrdinalHome(i,m) == Cardinality({n \in Machines : n < m}) = i-1
AppHome(i,m) == Cardinality({n \in Machines : n < m}) = (i-1) % Cardinality(Machines)
AllocationBudget == CASE Mode = "app" -> Cardinality(Items)
                         [] Mode \in {"reservation","delete","quota"} -> 4
                         [] OTHER -> 3
Spend(k) == used' = [used EXCEPT ![k] = @ + 1]

Init ==
  /\ db = [rows |-> [i \in Items |-> {}], reserved |-> [m \in Machines |-> 0],
           phase |-> [m \in Machines |-> IF Mode = "shortage" THEN "Cordoned" ELSE "Active"],
           replicas |-> CASE Mode = "app" -> 0 [] Mode \in {"ordinals","quota"} -> 3
                            [] Mode = "pending" -> 1 [] OTHER -> 2,
           exists |-> Mode # "app", epoch |-> 1, scaleVersion |-> 0, serial |-> 0,
           shortageEpoch |-> [i \in Items |-> IF Mode = "shortage" /\ i <= 2 THEN 1 ELSE 0],
           events |-> [i \in Items |-> [e \in 1..2 |-> 0]]]
  /\ leader = [term |-> 0, quorum |-> TRUE, blocked |-> FALSE]
  /\ channel = [queue |-> [c \in Clients |-> None], held |-> None, heldBy |-> 0,
                 scale |-> {}, committedScales |-> 0, lastCommittedCount |-> 3,
                 staleRejected |-> FALSE, appConcurrent |-> FALSE]
  /\ runtime = [ready |-> {}, failed |-> {}, down |-> {}, receipt |-> NoReceipt, hadConfirmedRelease |-> FALSE]
  /\ used = [k \in Keys |-> 0]
  /\ bad = {}
TypeOK ==
  /\ db \in [rows : [Items -> SUBSET Rows], reserved : [Machines -> 0..6],
              phase : [Machines -> Phases], replicas : 0..Cardinality(Items),
              exists : BOOLEAN, epoch : 1..2, scaleVersion : 0..2,
              serial : 0..6, shortageEpoch : [Items -> 0..2], events : [Items -> [1..2 -> 0..2]]]
  /\ leader \in [term : 0..LeaderBudget, quorum : BOOLEAN, blocked : BOOLEAN]
  /\ channel \in [queue : [Clients -> Proposal \cup {None}], held : Proposal \cup {None},
                    heldBy : Clients \cup {0}, scale : SUBSET Clients, committedScales : 0..2,
                    lastCommittedCount : 0..3, staleRejected : BOOLEAN, appConcurrent : BOOLEAN]
  /\ runtime \in [ready : SUBSET Items, failed : SUBSET Items, down : SUBSET Machines,
                    receipt : Receipt \cup {NoReceipt}, hadConfirmedRelease : BOOLEAN]
  /\ used \in [Keys -> Nat]
  /\ bad \subseteq {"ordinals","delete","eligibility","dependency"}

CommitAppBlueprint(c) ==
  /\ Mode = "app" /\ c \in Clients /\ ~db.exists /\ leader.quorum
  /\ db' = [db EXCEPT !.exists = TRUE, !.replicas = Cardinality(Items)]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>

StageAllocate(c,i,m) ==
  /\ Want(i) /\ ~Has(i) /\ (Fresh(i,m) \/ (Mode="shortage" /\ m=1)) /\ channel.queue[c] = None
  /\ Mode = "ordinals" => OrdinalHome(i,m)
  /\ Mode = "app" => AppHome(i,m)
  /\ (Mode = "owner" => i = 1)
  /\ Mode = "ordinals" \/ db.serial < AllocationBudget
  /\ (Mode = "pending" => ~leader.blocked)
  /\ channel' = [channel EXCEPT !.queue[c] = [item |-> i, node |-> m, epoch |-> db.epoch],
         !.appConcurrent = @ \/ (Mode = "app" /\ \E other \in Clients \ {c} : channel.queue[other] # None)]
  /\ UNCHANGED <<db, leader, runtime, used, bad>>

ApplyAllocate(p, nextChannel) ==
  LET i == p.item IN
  LET m == p.node IN
  LET admissible ==
        /\ (Want(i) \/ (Mutant = "trust_scheduler_ordinal" /\ db.exists) \/
             (Mutant = "allocate_without_pod" /\ ~db.exists))
        /\ (p.epoch = db.epoch \/ Mutant = "allocate_without_pod")
        /\ (~Has(i) \/ Mutant = "no_owner_check_in_apply")
        /\ (db.phase[m] = "Active" \/ Mutant = "no_eligibility_check_in_apply")
        /\ (Load(AllRows,m) < Capacity \/ Mutant = "no_capacity_check_in_apply")
        /\ (Mode # "isolation" \/ IsolationOK(i,m) \/ Mutant = "no_isolation_check_in_apply")
        /\ (Mode # "quota" \/ Cardinality(AllRows) < Quota \/ Mutant = "quota_from_scheduler")
  IN
  /\ p # None /\ leader.quorum
  /\ Mode = "ordinals" \/ db.serial < AllocationBudget
  /\ IF admissible
     THEN /\ channel' = nextChannel
          /\ db' = [db EXCEPT !.rows[i] = @ \cup {[node |-> m, uid |-> IF Mode \in {"ordinals","app"} THEN i ELSE db.serial+1,
                                                  stopping |-> FALSE]},
                              !.reserved[m] = @+1, !.serial = IF Mode = "ordinals" THEN @ ELSE @+1]
          /\ bad' = bad \cup {k \in {"ordinals","delete","eligibility"} :
                     (k = "ordinals" /\ i > db.replicas) \/
                     (k = "delete" /\ (~db.exists \/ p.epoch # db.epoch)) \/
                     (k = "eligibility" /\ db.phase[m] # "Active")}
          /\ UNCHANGED leader
     ELSE /\ channel' = [nextChannel EXCEPT !.staleRejected = @ \/
                    (Mode = "pending" /\ channel.held # None /\ nextChannel.held = None
                     /\ ~Has(i) /\ db.phase[m] = "Cordoned"
                     /\ \E c \in Clients \ {channel.heldBy} : channel.queue[c] # None)]
          /\ leader' = [leader EXCEPT !.blocked = Mutant = "no_repropose_after_reject"]
          /\ UNCHANGED db
          /\ UNCHANGED bad
  /\ UNCHANGED <<runtime,used>>

CommitQueued(c) == ApplyAllocate(channel.queue[c], [channel EXCEPT !.queue[c] = None])
CommitHeld == ApplyAllocate(channel.held, [channel EXCEPT !.held = None, !.heldBy = 0])

DelayProposal(c) ==
  /\ channel.queue[c] # None /\ channel.held = None /\ used["delay"] < DelayBudget
  /\ channel' = [channel EXCEPT !.held = channel.queue[c], !.queue[c] = None,
                                !.heldBy = IF Mode = "pending" THEN c ELSE 0]
  /\ Spend("delay")
  /\ UNCHANGED <<db,leader,runtime,bad>>
DuplicateProposal(c) ==
  /\ channel.queue[c] # None /\ channel.held = None /\ used["dup"] < DuplicateBudget
  /\ channel' = [channel EXCEPT !.held = channel.queue[c]]
  /\ Spend("dup")
  /\ UNCHANGED <<db,leader,runtime,bad>>
ElectLeader ==
  /\ leader.term < LeaderBudget
  /\ leader' = [leader EXCEPT !.term = @+1]
  /\ Spend("leader")
  /\ UNCHANGED <<db,channel,runtime,bad>>
LoseQuorum ==
  /\ leader.quorum /\ used["quorum"] < QuorumBudget
  /\ leader' = [leader EXCEPT !.quorum = FALSE]
  /\ Spend("quorum")
  /\ UNCHANGED <<db,channel,runtime,bad>>
RecoverQuorum ==
  /\ ~leader.quorum
  /\ leader' = [leader EXCEPT !.quorum = TRUE]
  /\ UNCHANGED <<db,channel,runtime,used,bad>>
ChangeMachine(m,s) ==
  /\ Mode = "eligibility"
  /\ m=1 /\ db.phase[m]="Active"
  /\ leader.quorum /\ s # db.phase[m]
  /\ s # "Unreachable"
  /\ db' = [db EXCEPT !.phase[m] = s]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
CordonedDuringProposal ==
  /\ Mode = "pending" /\ leader.quorum /\ channel.held # None
  /\ used["cordon"] < CordonBudget
  /\ LET m == channel.held.node IN
       /\ db.phase[m] = "Active"
       /\ db' = [db EXCEPT !.phase[m] = "Cordoned"]
  /\ Spend("cordon")
  /\ UNCHANGED <<leader,channel,runtime,bad>>
Uncordon(m) ==
  /\ Mode = "pending" /\ leader.quorum /\ db.phase[m] = "Cordoned"
  /\ db' = [db EXCEPT !.phase[m] = "Active"]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
FalseSuspicion(m) ==
  /\ leader.quorum /\ used["suspect"] < SuspicionBudget /\ db.phase[m] = "Active" /\ (Mode = "eligibility" => m=1)
  /\ db' = [db EXCEPT !.phase[m] = "Unreachable"]
  /\ Spend("suspect")
  /\ UNCHANGED <<leader,channel,runtime,bad>>
MarkStopping(rows) == {[r EXCEPT !.stopping = TRUE] : r \in rows}
CanScale(c,n) ==
  /\ Mode \in {"ordinals","quota","delete","shortage"} /\ c \notin channel.scale /\ leader.quorum /\ db.exists
  /\ Mode = "shortage" => n \in 1..2
CommitScale(c,n) ==
  /\ CanScale(c,n) /\ n # db.replicas
  /\ channel' = [channel EXCEPT !.scale = @ \cup {c},
          !.committedScales = IF Mode = "ordinals" THEN @+1 ELSE @,
          !.lastCommittedCount = IF Mode = "ordinals" THEN n ELSE @]
  /\ db' = [db EXCEPT !.replicas = n, !.scaleVersion = @+1,
                         !.rows = [i \in Items |-> IF i > n THEN MarkStopping(db.rows[i]) ELSE db.rows[i]],
                         !.shortageEpoch = [i \in Items |->
                           IF Mode = "shortage" /\ db.replicas < i /\ i <= n THEN @[i] + 1 ELSE @[i]]]
  /\ UNCHANGED <<leader,runtime,used,bad>>
AcknowledgeNoopScale(c) ==
  /\ CanScale(c,db.replicas)
  /\ channel' = [channel EXCEPT !.scale = @ \cup {c}]
  /\ db' = IF Mutant = "commit_noop_scale" THEN [db EXCEPT !.scaleVersion = @+1] ELSE db
  /\ UNCHANGED <<leader,runtime,used,bad>>
CommitDelete ==
  /\ Mode = "delete" /\ db.exists /\ db.epoch = 1 /\ leader.quorum
  /\ db' = [db EXCEPT !.exists = FALSE, !.rows = [i \in Items |-> MarkStopping(db.rows[i])]]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
CommitApply ==
  /\ Mode = "delete" /\ ~db.exists /\ leader.quorum
  /\ db' = [db EXCEPT !.exists = TRUE, !.epoch = 2]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
BeginRelease(i,r,path) ==
  /\ Mode = "reservation" /\ leader.quorum /\ ~r.stopping /\ path \in ReleasePaths
  /\ (path = "unreachable" => db.phase[r.node] = "Unreachable" \/ r.node \in runtime.down)
  /\ (path = "force" => r.node \in runtime.down)
  /\ (path = "failed_delete" => i \in runtime.failed)
  /\ db' = [db EXCEPT !.rows[i] = (@ \ {r}) \cup MarkStopping({r})]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
ConfirmRelease(i,r) ==
  /\ (Mode \in {"reservation","owner","ordinals","delete","quota","isolation"})
  /\ leader.quorum /\ (r.stopping \/ Mode = "owner")
  /\ Mutant # "leave_scaled_down_ordinals"
  /\ db' = [db EXCEPT !.rows[i] = @ \ {r},
              !.reserved[r.node] = IF Mutant = "release_leaks_reservation" THEN @ ELSE @-1]
  /\ runtime' = [runtime EXCEPT !.ready = @ \ {i}, !.failed = @ \ {i},
                               !.hadConfirmedRelease = @ \/ Mode = "reservation"]
  /\ UNCHANGED <<leader,channel,used,bad>>
CrashMachine(m) ==
  /\ used["crash"] < CrashBudget
  /\ runtime' = [runtime EXCEPT !.down = @ \cup {m}]
  /\ Spend("crash")
  /\ UNCHANGED <<db,leader,channel,bad>>
StartFailure(i) ==
  /\ Active(i) /\ i \notin runtime.ready /\ used["start"] < StartFailureBudget
  /\ runtime' = [runtime EXCEPT !.failed = @ \cup {i}]
  /\ Spend("start")
  /\ UNCHANGED <<db,leader,channel,bad>>
ReconcileStart(i) ==
  /\ Mode \in {"app","dependency","pending","reservation","ordinals"} /\ Active(i) /\ i \notin runtime.ready
  /\ \E r \in db.rows[i] : ~r.stopping /\ r.node \notin runtime.down
  /\ (Mode = "dependency" /\ i = 2) => (1 \in runtime.ready \/ Mutant = "ignore_depends_on")
  /\ Mutant # "never_start_listed"
  /\ runtime' = [runtime EXCEPT !.ready = @ \cup {i}, !.failed = @ \ {i}]
  /\ bad' = bad \cup {k \in {"dependency"} : i = 2 /\ 1 \notin runtime.ready}
  /\ UNCHANGED <<db,leader,channel,used>>
RecordStatus(i,r) ==
  /\ Mode = "delete" /\ leader.quorum /\ db.exists /\ ~r.stopping
  /\ runtime.receipt = NoReceipt
  /\ runtime' = [runtime EXCEPT !.receipt = [item |-> i, uid |-> r.uid, epoch |-> db.epoch]]
  /\ UNCHANGED <<db,leader,channel,used,bad>>
DuplicateRelease ==
  /\ Mode="reservation" /\ leader.quorum /\ runtime.hadConfirmedRelease
  /\ used["dup"] < DuplicateBudget
  /\ Spend("dup")
  /\ UNCHANGED <<db,leader,channel,runtime,bad>>
DuplicateStatus ==
  /\ Mode = "delete" /\ leader.quorum /\ runtime.receipt # NoReceipt
  /\ used["dup"] < DuplicateBudget
  /\ LET report == runtime.receipt
         current == db.exists /\ report.epoch = db.epoch /\
                    \E row \in db.rows[report.item] : row.uid = report.uid /\ ~row.stopping
         applied == current \/ Mutant = "status_ignores_pod_incarnation"
     IN bad' = IF applied /\ ~current THEN bad \cup {"delete"} ELSE bad
  /\ Spend("dup")
  /\ UNCHANGED <<db,leader,channel,runtime>>
InShortage(i) ==
  Mode = "shortage" /\ Want(i) /\ ~Has(i) /\ (\A m \in Machines : ~Fresh(i,m))
ReportedShortage(i) ==
  db.shortageEpoch[i] # 0 /\ db.events[i][db.shortageEpoch[i]] > 0
RecordShortage(i) ==
  /\ InShortage(i) /\ leader.quorum /\ Mutant # "skip_shortage_event"
  /\ LET count == db.events[i][db.shortageEpoch[i]] IN
       count = 0 \/ (Mutant = "no_shortage_dedupe" /\ count = 1)
  /\ db' = [db EXCEPT !.events[i][db.shortageEpoch[i]] = @+1]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>

Next ==
  \/ \E c \in Clients :
       \/ \E i \in Items, m \in Machines : StageAllocate(c,i,m)
       \/ CommitAppBlueprint(c)
       \/ CommitQueued(c) \/ DelayProposal(c) \/ DuplicateProposal(c)
       \/ AcknowledgeNoopScale(c)
       \/ \E n \in 0..3 : CommitScale(c,n)
  \/ CommitHeld \/ ElectLeader \/ LoseQuorum \/ RecoverQuorum \/ CommitDelete \/ CommitApply
  \/ CordonedDuringProposal \/ DuplicateRelease \/ DuplicateStatus
  \/ \E m \in Machines : (\E s \in Phases : ChangeMachine(m,s)) \/ FalseSuspicion(m) \/ CrashMachine(m) \/ Uncordon(m)
  \/ \E i \in Items :
       \/ ReconcileStart(i) \/ StartFailure(i) \/ RecordShortage(i)
       \/ \E r \in db.rows[i] :
            \/ ConfirmRelease(i,r) \/ RecordStatus(i,r)
            \/ \E path \in ReleasePaths : BeginRelease(i,r,path)

Spec == Init /\ [][Next]_vars
Retry(i) == \E c \in Clients, m \in Machines : StageAllocate(c,i,m)
LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)
            /\ (\A c \in Clients : WF_vars(CommitQueued(c)))
            /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))
ShortageSpec == Spec /\ (\A i \in Items : WF_vars(RecordShortage(i)))
ReleaseStopping(i) == \E r \in db.rows[i] : ConfirmRelease(i,r)
OrdinalSpec == LiveSpec /\ (\A i \in Items : WF_vars(ReleaseStopping(i)))

CON008_OrdinalsWithinReplicas ==
  /\ "ordinals" \notin bad
  /\ db.scaleVersion = channel.committedScales
  /\ db.replicas = channel.lastCommittedCount
OrdinalsConverged ==
  /\ runtime.ready = 1..db.replicas
  /\ \A i \in Items : IF Want(i) THEN Active(i) ELSE ~Has(i)
CON008_OrdinalsEventuallyConverge == <>[]OrdinalsConverged
RacingScalesConverge ==
  /\ channel.committedScales = 2 /\ db.replicas = 2 /\ OrdinalsConverged
  /\ used["leader"] > 0 /\ used["delay"] > 0
NotRacingScalesConverge == ~RacingScalesConverge
CON009_NothingAfterDelete == "delete" \notin bad
CON010_NoAllocationOnIneligibleMachine == "eligibility" \notin bad
CON011_IsolationHeld ==
  \A i,j \in Items, m \in Machines : Isolated(i,j) => Load(db.rows[i],m) = 0 \/ Load(db.rows[j],m) = 0
CON012_SingleOwner == \A i \in Items : Cardinality(db.rows[i]) <= 1
AllAppInstancesReady ==
  /\ db.exists /\ runtime.ready = Items
  /\ \A p \in Pods : \A i \in PodInstances[p] : Cardinality(db.rows[i]) = 1 /\ Active(i)
AllInstancesRunning == AllAppInstancesReady /\ channel.appConcurrent
NotAllInstancesRunning == ~AllInstancesRunning
COR034_AllInstancesEventuallyRunning == db.exists ~> AllAppInstancesReady
COR042_DependsOnOrder == "dependency" \notin bad
REC011_PendingEventuallyRuns ==
  (<>[](leader.quorum /\ (Active(1) \/ \E m \in Machines : Fresh(1,m))))
     => (Want(1) ~> (1 \in runtime.ready))
PendingRecoveredAfterStaleReject ==
  /\ channel.staleRejected /\ 1 \in runtime.ready
  /\ used["leader"] > 0 /\ used["quorum"] > 0 /\ leader.quorum
  /\ \A m \in Machines : db.phase[m] = "Active"
NotPendingRecoveredAfterStaleReject == ~PendingRecoveredAfterStaleReject
RES006_NoLeakedReservation == \A m \in Machines : db.reserved[m] = Load(AllRows,m)
RES008_AppQuotaHeld == Cardinality(AllRows) <= Quota
RES009_NoOverCapacity == \A m \in Machines : Load(AllRows,m) <= Capacity
RES011_OneCapacityEventPerShortage ==
  \A i \in Items, e \in 1..2 : db.events[i][e] <= IF e <= db.shortageEpoch[i] THEN 1 ELSE 0
RES011_PersistentShortageEmitsEvent ==
  \A i \in Items : InShortage(i) ~> (~InShortage(i) \/ ReportedShortage(i))
ShortagesRecurAfterScale ==
  /\ db.events[1][1] = 1 /\ db.events[2][1] = 1 /\ db.events[2][2] = 1
  /\ used["leader"] > 0 /\ used["dup"] > 0
NotShortagesRecurAfterScale == ~ShortagesRecurAfterScale
=============================================================================
