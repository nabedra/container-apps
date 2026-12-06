--------------------------- MODULE WorkloadPlacement ---------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS Mode, Mutant, Machines, Clients, LeaderBudget, DelayBudget, DuplicateBudget,
          SuspicionBudget, QuorumBudget, CrashBudget, StartFailureBudget

Rows == [node : Machines, uid : 1..6, stopping : BOOLEAN]
Items == 1..3
Phases == {"Active", "Cordoned", "Draining", "Leaving", "Unreachable", "Registered", "Removed"}
None == [item |-> 0, node |-> 0, epoch |-> 0]
Proposal == [item : Items, node : Machines, epoch : 1..2]
VARIABLES db, leader, channel, runtime, used, bad
vars == <<db, leader, channel, runtime, used, bad>>
Keys == {"leader", "delay", "dup", "suspect", "quorum", "crash", "start"}
ReleasePaths == {"scale", "delete", "rollback", "job_done", "failed_delete", "drain", "unreachable", "force"}
Load(rows, m) == Cardinality({x \in rows : x.node = m})
Has(i) == db.rows[i] # {}
Want(i) == db.exists /\ i <= db.replicas
Active(i) == \E row \in db.rows[i] : ~row.stopping
Capacity == CASE Mode = "quota" -> 4 [] Mode = "isolation" -> 2 [] OTHER -> 1
Quota == 2
AllRows == UNION {db.rows[i] : i \in Items}
Isolated(i, j) == IF i = 1 \/ j = 1 THEN i # j ELSE (i = 2 \/ j = 2) /\ i # j
IsolationOK(i, m) == \A j \in Items : Isolated(i,j) => Load(db.rows[j],m) = 0
Fresh(i,m) == /\ db.phase[m] = "Active"
              /\ Load(AllRows,m) < Capacity
              /\ (Mode = "isolation" => IsolationOK(i,m))
              /\ (Mode = "quota" => Cardinality(AllRows) < Quota)
Spend(k) == used' = [used EXCEPT ![k] = @ + 1]

Init ==
  /\ db = [rows |-> [i \in Items |-> {}], reserved |-> [m \in Machines |-> 0],
           phase |-> [m \in Machines |-> IF Mode = "shortage" THEN "Cordoned" ELSE "Active"], replicas |-> IF Mode \in {"ordinals","quota"} THEN 3 ELSE IF Mode = "pending" THEN 1 ELSE 2,
           exists |-> TRUE, epoch |-> 1, scaleVersion |-> 0, serial |-> 0, shortages |-> 0, events |-> 0]
  /\ leader = [term |-> 0, quorum |-> TRUE, blocked |-> FALSE]
  /\ channel = [queue |-> [c \in Clients |-> None], held |-> None, scale |-> {}]
  /\ runtime = [ready |-> {}, failed |-> {}, down |-> {}, receipts |-> {}, removed |-> {}]
  /\ used = [k \in Keys |-> 0]
  /\ bad = {}
TypeOK ==
  /\ db \in [rows : [Items -> SUBSET Rows], reserved : [Machines -> 0..6],
              phase : [Machines -> Phases], replicas : 0..3, exists : BOOLEAN, epoch : 1..2, scaleVersion : 0..2,
              serial : 0..6, shortages : 0..1, events : 0..2]
  /\ leader \in [term : 0..LeaderBudget, quorum : BOOLEAN, blocked : BOOLEAN]
  /\ channel \in [queue : [Clients -> Proposal \cup {None}], held : Proposal \cup {None},
                    scale : SUBSET Clients]
  /\ runtime \in [ready : SUBSET Items, failed : SUBSET Items, down : SUBSET Machines,
                    receipts : SUBSET (Items \X (1..6)), removed : SUBSET (Items \X (1..6))]
  /\ used \in [Keys -> Nat]
  /\ bad \subseteq {"ordinals","delete","eligibility","dependency"}

StageAllocate(c,i,m) ==
  /\ Want(i) /\ ~Has(i) /\ (Fresh(i,m) \/ (Mode="shortage" /\ i=1 /\ m=1)) /\ channel.queue[c] = None
  /\ (Mode = "owner" => i = 1)
  /\ db.serial < (IF Mode \in {"reservation","delete","ordinals","quota"} THEN 4 ELSE 3)
  /\ (Mode = "pending" => ~leader.blocked)
  /\ channel' = [channel EXCEPT !.queue[c] = [item |-> i, node |-> m, epoch |-> db.epoch]]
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
  /\ p # None /\ leader.quorum /\ db.serial < (IF Mode \in {"reservation","delete","ordinals","quota"} THEN 4 ELSE 3)
  /\ channel' = nextChannel
  /\ IF admissible
     THEN /\ db' = [db EXCEPT !.rows[i] = @ \cup {[node |-> m, uid |-> db.serial+1, stopping |-> FALSE]},
                              !.reserved[m] = @+1, !.serial = @+1]
          /\ bad' = bad \cup {k \in {"ordinals","delete","eligibility"} :
                     (k = "ordinals" /\ i > db.replicas) \/
                     (k = "delete" /\ (~db.exists \/ p.epoch # db.epoch)) \/
                     (k = "eligibility" /\ db.phase[m] # "Active")}
          /\ UNCHANGED leader
     ELSE /\ leader' = [leader EXCEPT !.blocked = Mutant = "no_repropose_after_reject"]
          /\ db' = IF Mode="shortage" /\ db.events<2
                     THEN [db EXCEPT !.shortages=1, !.events=IF @=0 \/ Mutant="no_shortage_dedupe" THEN @+1 ELSE @]
                     ELSE db
          /\ UNCHANGED bad
  /\ UNCHANGED <<runtime,used>>

CommitQueued(c) == ApplyAllocate(channel.queue[c], [channel EXCEPT !.queue[c] = None])
CommitHeld == ApplyAllocate(channel.held, [channel EXCEPT !.held = None])

DelayProposal(c) ==
  /\ channel.queue[c] # None /\ channel.held = None /\ used["delay"] < DelayBudget
  /\ channel' = [channel EXCEPT !.held = channel.queue[c], !.queue[c] = None]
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
  /\ Mode \in {"eligibility","pending"}
  /\ IF Mode = "eligibility" THEN m=1 /\ db.phase[m]="Active" ELSE used["delay"]>0
  /\ leader.quorum /\ s # db.phase[m]
  /\ (Mode = "pending" => (s \in {"Active","Cordoned"} /\ m = 1))
  /\ s # "Unreachable"
  /\ db' = [db EXCEPT !.phase[m] = s]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>
FalseSuspicion(m) ==
  /\ leader.quorum /\ used["suspect"] < SuspicionBudget /\ db.phase[m] = "Active" /\ (Mode = "eligibility" => m=1)
  /\ db' = [db EXCEPT !.phase[m] = "Unreachable"]
  /\ Spend("suspect")
  /\ UNCHANGED <<leader,channel,runtime,bad>>
MarkStopping(rows) == {[r EXCEPT !.stopping = TRUE] : r \in rows}
CommitScale(c,n) ==
  /\ Mode \in {"ordinals","quota","delete"} /\ c \notin channel.scale /\ leader.quorum /\ db.exists
  /\ channel' = [channel EXCEPT !.scale = @ \cup {c}]
  /\ db' = [db EXCEPT !.replicas = n, !.scaleVersion = IF n=db.replicas THEN @ ELSE @+1,
                         !.rows = [i \in Items |-> IF i > n THEN MarkStopping(db.rows[i]) ELSE db.rows[i]]]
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
  /\ db' = [db EXCEPT !.rows[i] = @ \ {r},
              !.reserved[r.node] = IF Mutant = "release_leaks_reservation" THEN @ ELSE @-1]
  /\ runtime' = [runtime EXCEPT !.ready = @ \ {i}, !.failed = @ \ {i},
                               !.removed = IF Mode="reservation" THEN @ \cup {<<i,r.uid>>} ELSE @]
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
  /\ Mode \in {"app","dependency","pending","reservation"} /\ Active(i) /\ i \notin runtime.ready
  /\ \E r \in db.rows[i] : ~r.stopping /\ r.node \notin runtime.down
  /\ (Mode \in {"app","dependency"} /\ i = 2) => (1 \in runtime.ready \/ Mutant = "ignore_depends_on")
  /\ Mutant # "never_start_listed"
  /\ runtime' = [runtime EXCEPT !.ready = @ \cup {i}, !.failed = @ \ {i}]
  /\ bad' = bad \cup {k \in {"dependency"} : i = 2 /\ 1 \notin runtime.ready}
  /\ UNCHANGED <<db,leader,channel,used>>
RecordStatus(i,r) ==
  /\ Mode = "delete" /\ leader.quorum /\ db.exists /\ ~r.stopping
  /\ <<i,r.uid>> \notin runtime.receipts
  /\ runtime' = [runtime EXCEPT !.receipts = @ \cup {<<i,r.uid>>}]
  /\ UNCHANGED <<db,leader,channel,used,bad>>
DuplicateRelease(i,uid) ==
  /\ Mode="reservation" /\ leader.quorum /\ <<i,uid>> \in runtime.removed
  /\ used["dup"] < DuplicateBudget
  /\ Spend("dup")
  /\ UNCHANGED <<db,leader,channel,runtime,bad>>
DuplicateStatus(i,r) ==
  /\ Mode = "delete" /\ <<i,r.uid>> \in runtime.receipts /\ used["dup"] < DuplicateBudget
  /\ Spend("dup")
  /\ UNCHANGED <<db,leader,channel,runtime,bad>>
RecordShortage ==
  /\ Mode = "shortage" /\ leader.quorum /\ db.events < 2
  /\ (\A m \in Machines : ~Fresh(1,m))
  /\ db' = [db EXCEPT !.shortages = 1,
                         !.events = IF @ = 0 \/ Mutant = "no_shortage_dedupe" THEN @+1 ELSE @]
  /\ UNCHANGED <<leader,channel,runtime,used,bad>>

Next ==
  \/ \E c \in Clients :
       \/ \E i \in Items, m \in Machines : StageAllocate(c,i,m)
       \/ CommitQueued(c) \/ DelayProposal(c) \/ DuplicateProposal(c)
       \/ \E n \in 0..3 : CommitScale(c,n)
  \/ CommitHeld \/ ElectLeader \/ LoseQuorum \/ RecoverQuorum \/ CommitDelete \/ CommitApply \/ RecordShortage
  \/ \E m \in Machines : (\E s \in Phases : ChangeMachine(m,s)) \/ FalseSuspicion(m) \/ CrashMachine(m)
  \/ \E i \in Items :
       \/ ReconcileStart(i) \/ StartFailure(i)
       \/ \E uid \in 1..6 : DuplicateRelease(i,uid)
       \/ \E r \in db.rows[i] :
            \/ ConfirmRelease(i,r) \/ RecordStatus(i,r) \/ DuplicateStatus(i,r)
            \/ \E path \in ReleasePaths : BeginRelease(i,r,path)

Spec == Init /\ [][Next]_vars
Retry(i) == \E c \in Clients, m \in Machines : StageAllocate(c,i,m)
LiveSpec == Spec /\ WF_vars(RecoverQuorum) /\ WF_vars(CommitHeld)
            /\ (\A c \in Clients : WF_vars(CommitQueued(c)))
            /\ (\A i \in Items : WF_vars(Retry(i)) /\ WF_vars(ReconcileStart(i)))

CON008_OrdinalsWithinReplicas == "ordinals" \notin bad
CON009_NothingAfterDelete == "delete" \notin bad
CON010_NoAllocationOnIneligibleMachine == "eligibility" \notin bad
CON011_IsolationHeld ==
  \A i,j \in Items, m \in Machines : Isolated(i,j) => Load(db.rows[i],m) = 0 \/ Load(db.rows[j],m) = 0
CON012_SingleOwner == \A i \in Items : Cardinality(db.rows[i]) <= 1
AllInstancesRunning == {1,2} \subseteq runtime.ready
NotAllInstancesRunning == ~AllInstancesRunning
COR034_AllInstancesEventuallyRunning == TRUE ~> AllInstancesRunning
COR042_DependsOnOrder == "dependency" \notin bad
REC011_PendingEventuallyRuns ==
  (<>[](\E m \in Machines : db.phase[m]="Active")) => (Want(1) ~> (1 \in runtime.ready))
RES006_NoLeakedReservation == \A m \in Machines : db.reserved[m] = Load(AllRows,m)
RES008_AppQuotaHeld == Cardinality(AllRows) <= Quota
RES009_NoOverCapacity == \A m \in Machines : Load(AllRows,m) <= Capacity
RES011_OneCapacityEventPerShortage == db.events <= db.shortages
=============================================================================
