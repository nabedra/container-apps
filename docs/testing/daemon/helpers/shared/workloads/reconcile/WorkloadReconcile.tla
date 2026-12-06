-------------------------- MODULE WorkloadReconcile ---------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS Mode, Mutant, Machines, Clients, DelayBudget, DuplicateBudget, ReorderBudget,
          LossBudget, SuspectBudget, QuorumBudget, CrashBudget, PartitionBudget,
          RebootBudget, ForceBudget, ExitBudget, RuntimeBudget, LeaderBudget
Ids == 1..2
Versions == 0..2
Statuses == {"ready","failed","removed"}
Reports == [uid : Ids, status : Statuses]
Snap == [base : Versions, pos : Versions]
None == [base |-> 0, pos |-> 3]
VARIABLES db, cache, docker, daemon, wire, env, used, bad
vars == <<db, cache, docker, daemon, wire, env, used, bad>>
Keys == {"delay","duplicate","reorder","loss","suspect","quorum","crash","partition",
         "reboot","force","exit","runtime","leader"}
RowAt(pos) == CASE pos=0 -> 1 [] pos=1 -> 0 [] OTHER -> 2
Owns(uid) == RowAt(db.pos) = uid
Connected == env.quorum /\ ~env.partition /\ daemon.up
Running == docker.running # {}
Stateful == Mode = "boot"
Spend(k) == used' = [used EXCEPT ![k] = @ + 1]
Good == ~cache.corrupt /\ cache.pos = db.pos /\ cache.row = RowAt(db.pos)
Packet(base,pos) == [base |-> base, pos |-> pos]
MayMutate == Mode \in {"views","status","quorum","boot","capacity"}
InitiallyRunning == Mode \in {"adopt","quorum","restart","cache","boot","capacity","runtime"}
Init ==
  /\ \E m \in Machines, c \in Clients :
       db = [node |-> m, client |-> c, pos |-> 0, status |-> "pending", events |-> 0]
  /\ cache = [pos |-> 0, row |-> 1, high |-> 0, full |-> FALSE, corrupt |-> FALSE]
  /\ docker = [pulled |-> {}, probed |-> {}, stopping |-> {}, created |-> IF InitiallyRunning THEN {1} ELSE {},
                running |-> IF InitiallyRunning THEN {1} ELSE {}]
  /\ daemon = [up |-> TRUE, confirmed |-> TRUE, attested |-> TRUE, known |-> docker.created]
  /\ wire = [held |-> None, copy |-> None, report |-> {}, sent |-> {}]
  /\ env = [quorum |-> TRUE, partition |-> FALSE, runtime |-> TRUE, term |-> 0]
  /\ used = [k \in Keys |-> 0]
  /\ bad = {}
TypeOK ==
  /\ db \in [node : Machines, client : Clients, pos : Versions,
              status : Statuses \cup {"pending"}, events : 0..2]
  /\ cache \in [pos : Versions, row : 0..2, high : Versions, full : BOOLEAN, corrupt : BOOLEAN]
  /\ docker \in [pulled : SUBSET Ids, probed : SUBSET Ids, stopping : SUBSET Ids, created : SUBSET Ids, running : SUBSET Ids]
  /\ daemon \in [up : BOOLEAN, confirmed : BOOLEAN, attested : BOOLEAN, known : SUBSET Ids]
  /\ wire \in [held : Snap \cup {None}, copy : Snap \cup {None}, report : SUBSET Reports, sent : SUBSET Reports]
  /\ env \in [quorum : BOOLEAN, partition : BOOLEAN, runtime : BOOLEAN, term : 0..LeaderBudget]
  /\ used \in [Keys -> Nat]
  /\ bad \subseteq {"cursor","resurrect","status","stop","duplicate","fence","runtime","capacity","adopt"}

CommitRelease(c) ==
  /\ MayMutate /\ c = db.client /\ env.quorum /\ db.pos = 0 /\ ~Stateful
  /\ db' = [db EXCEPT !.pos = 1, !.status = "pending", !.events = 0]
  /\ UNCHANGED <<cache,docker,daemon,wire,env,used,bad>>
ApplyForce(c) ==
  /\ Stateful /\ c = db.client /\ env.quorum /\ db.pos = 0
  /\ ~Running /\ (~daemon.up \/ ~daemon.confirmed) /\ used["force"] < ForceBudget
  /\ db' = [db EXCEPT !.pos = 1]
  /\ Spend("force")
  /\ UNCHANGED <<cache,docker,daemon,wire,env,bad>>
CommitAllocate(c) ==
  /\ MayMutate /\ c # db.client /\ env.quorum /\ db.pos = 1
  /\ db' = [db EXCEPT !.pos = 2, !.status = "pending", !.events = 0]
  /\ UNCHANGED <<cache,docker,daemon,wire,env,used,bad>>
ApplyAnswer(a,full) ==
  /\ daemon.up
  /\ IF cache.corrupt /\ ~full
      THEN /\ cache' = [cache EXCEPT !.full = Mutant # "ignore_digest_mismatch"]
           /\ UNCHANGED <<daemon,bad>>
      ELSE IF (a.pos >= cache.pos /\ (full \/ a.base = cache.pos))
              \/ (Mutant = "apply_older_delta" /\ ~full /\ a.base < cache.pos)
           THEN /\ cache' = [pos |-> a.pos, row |-> RowAt(a.pos),
                              high |-> IF a.pos > cache.high THEN a.pos ELSE cache.high,
                              full |-> FALSE, corrupt |-> FALSE]
                /\ daemon' = [daemon EXCEPT !.confirmed = @ \/ (Connected /\ a.pos=db.pos),
                                  !.attested = @ \/ (Connected /\ a.pos=db.pos)]
                /\ bad' = bad \cup {k \in {"cursor","resurrect"} :
                        (k="cursor" /\ a.pos < cache.high) \/ (k="resurrect" /\ RowAt(a.pos)=1 /\ cache.high>=1)}
           ELSE /\ cache' = [cache EXCEPT !.full = TRUE]
                /\ UNCHANGED <<daemon,bad>>
ServeView ==
  /\ Connected /\ (db.pos # cache.pos \/ cache.full \/ ~daemon.confirmed \/ cache.corrupt)
  /\ ApplyAnswer(Packet(cache.pos, db.pos),cache.full)
  /\ UNCHANGED <<db,docker,wire,env,used>>
DelayView ==
  /\ Connected /\ wire.held = None /\ used["delay"] < DelayBudget
  /\ wire' = [wire EXCEPT !.held = Packet(cache.pos,db.pos)]
  /\ Spend("delay")
  /\ UNCHANGED <<db,cache,docker,daemon,env,bad>>
DuplicateView ==
  /\ wire.held # None /\ wire.copy = None /\ used["duplicate"] < DuplicateBudget
  /\ Mode = "views"
  /\ wire' = [wire EXCEPT !.copy = wire.held]
  /\ Spend("duplicate")
  /\ UNCHANGED <<db,cache,docker,daemon,env,bad>>
ReorderView ==
  /\ Connected /\ wire.held # None /\ cache.pos < db.pos /\ wire.held.pos < db.pos
  /\ used["reorder"] < ReorderBudget
  /\ ApplyAnswer(Packet(cache.pos,db.pos), FALSE)
  /\ Spend("reorder")
  /\ UNCHANGED <<db,docker,wire,env>>
DeliverHeld ==
  /\ wire.held # None
  /\ ApplyAnswer(wire.held,FALSE)
  /\ wire' = [wire EXCEPT !.held = None]
  /\ UNCHANGED <<db,docker,env,used>>
DeliverCopy ==
  /\ wire.copy # None
  /\ ApplyAnswer(wire.copy,FALSE)
  /\ wire' = [wire EXCEPT !.copy = None]
  /\ UNCHANGED <<db,docker,env,used>>
DropDelta ==
  /\ Connected /\ used["loss"] < LossBudget
  /\ cache' = [cache EXCEPT !.corrupt = TRUE]
  /\ Spend("loss")
  /\ UNCHANGED <<db,docker,daemon,wire,env,bad>>
MachineDaemonCrash ==
  /\ daemon.up /\ used["crash"] < CrashBudget
  /\ daemon' = [up |-> FALSE, confirmed |-> FALSE, attested |-> FALSE, known |-> {}]
  /\ Spend("crash")
  /\ UNCHANGED <<db,cache,docker,wire,env,bad>>
MachineDaemonRestart ==
  /\ ~daemon.up
  /\ daemon' = [daemon EXCEPT !.up = TRUE,
                 !.confirmed = Mutant = "prefix_fence_on_host_boot_only"]
  /\ UNCHANGED <<db,cache,docker,wire,env,used,bad>>
HostReboot ==
  /\ used["reboot"] < RebootBudget
  /\ daemon' = [up |-> TRUE, confirmed |-> FALSE, attested |-> FALSE, known |-> {}]
  /\ docker' = [docker EXCEPT !.running = {}, !.created = {}, !.stopping = {}]
  /\ Spend("reboot")
  /\ UNCHANGED <<db,cache,wire,env,bad>>
PollFailure ==
  /\ Mode="quorum" /\ daemon.up /\ ~Connected /\ cache.row # 0
  /\ cache' = IF Mutant = "stop_on_poll_failure" THEN [cache EXCEPT !.row = 0] ELSE cache
  /\ UNCHANGED <<db,docker,daemon,wire,env,used,bad>>
LoseQuorum ==
  /\ env.quorum /\ used["quorum"] < QuorumBudget
  /\ env' = [env EXCEPT !.quorum = FALSE]
  /\ Spend("quorum")
  /\ UNCHANGED <<db,cache,docker,daemon,wire,bad>>
Partition ==
  /\ ~env.partition /\ used["partition"] < PartitionBudget
  /\ env' = [env EXCEPT !.partition = TRUE]
  /\ Spend("partition")
  /\ UNCHANGED <<db,cache,docker,daemon,wire,bad>>
Heal ==
  /\ ~env.quorum \/ env.partition
  /\ env' = [env EXCEPT !.quorum = TRUE, !.partition = FALSE]
  /\ UNCHANGED <<db,cache,docker,daemon,wire,used,bad>>
ElectLeader ==
  /\ env.term < LeaderBudget
  /\ env' = [env EXCEPT !.term = @+1]
  /\ Spend("leader")
  /\ UNCHANGED <<db,cache,docker,daemon,wire,bad>>
ContainerExit ==
  /\ Running /\ used["exit"] < ExitBudget
  /\ docker' = [docker EXCEPT !.running = {}]
  /\ Spend("exit")
  /\ UNCHANGED <<db,cache,daemon,wire,env,bad>>
RuntimeOutage ==
  /\ env.runtime /\ used["runtime"] < RuntimeBudget
  /\ env' = [env EXCEPT !.runtime = FALSE]
  /\ Spend("runtime")
  /\ UNCHANGED <<db,cache,docker,daemon,wire,bad>>
RecoverRuntime ==
  /\ ~env.runtime
  /\ env' = [env EXCEPT !.runtime = TRUE]
  /\ UNCHANGED <<db,cache,docker,daemon,wire,used,bad>>

AdoptContainer ==
  /\ daemon.up /\ env.runtime /\ cache.row \in docker.created \ daemon.known
  /\ daemon' = [daemon EXCEPT !.known = @ \cup {cache.row}]
  /\ bad' = bad \cup (IF Mutant = "recreate_on_adopt" THEN {"adopt"} ELSE {})
  /\ UNCHANGED <<db,cache,docker,wire,env,used>>
PullDigest ==
  /\ Mode="duplicate" /\ daemon.up /\ env.runtime /\ cache.row # 0 /\ cache.row \notin docker.pulled
  /\ docker' = [docker EXCEPT !.pulled = @ \cup {cache.row}]
  /\ UNCHANGED <<db,cache,daemon,wire,env,used,bad>>
CreateContainer ==
  /\ Mode="duplicate" /\ daemon.up /\ env.runtime
  /\ cache.row \in docker.pulled \ docker.created
  /\ docker' = [docker EXCEPT !.created = @ \cup {cache.row}]
  /\ UNCHANGED <<db,cache,daemon,wire,env,used,bad>>
ReadinessProbe ==
  /\ Mode="duplicate" /\ daemon.up /\ env.runtime
  /\ cache.row \in docker.running \ docker.probed
  /\ docker' = [docker EXCEPT !.probed = @ \cup {cache.row}]
  /\ UNCHANGED <<db,cache,daemon,wire,env,used,bad>>
RecordContainer ==
  /\ daemon.up /\ env.runtime /\ cache.row \in docker.created \ daemon.known
  /\ daemon' = [daemon EXCEPT !.known = @ \cup {cache.row}]
  /\ UNCHANGED <<db,cache,docker,wire,env,used,bad>>
ReconcileStart ==
  /\ cache.row # 0 /\ daemon.up /\ env.runtime /\ (Mode="duplicate" => cache.row \in docker.created)
  /\ cache.row \notin docker.running \/
       (Mutant = "adopt_only_recorded" /\ used["crash"]>0 /\ cache.row \notin daemon.known)
  /\ ~Stateful \/ daemon.confirmed
  /\ (Mutant \notin {"wait_for_voter_always","restart_needs_voter"} \/ Connected)
  /\ (Mode # "capacity" \/ docker.created \ {cache.row} = {} \/ Mutant = "start_before_remove")
  /\ docker' = [docker EXCEPT !.created = @ \cup {cache.row}, !.running = @ \cup {cache.row}]
  /\ bad' = bad \cup {k \in {"duplicate","fence","capacity"} :
        (k="duplicate" /\ cache.row \in docker.running) \/
        (k="fence" /\ Stateful /\ (~daemon.attested \/ ~Owns(cache.row))) \/
        (k="capacity" /\ Mode = "capacity" /\ docker.running \ {cache.row} # {})}
  /\ UNCHANGED <<db,cache,daemon,wire,env,used>>
RequestUnlistedStop(uid) ==
  /\ Mode="capacity" /\ daemon.up /\ env.runtime
  /\ uid \in docker.created \ docker.stopping /\ uid # cache.row
  /\ docker' = [docker EXCEPT !.stopping = @ \cup {uid}]
  /\ UNCHANGED <<db,cache,daemon,wire,env,used,bad>>
StopUnlisted(uid) ==
  /\ (Mode="capacity" => uid \in docker.stopping)
  /\ daemon.up /\ env.runtime /\ uid \in docker.created /\ uid # cache.row
  /\ docker' = [docker EXCEPT !.created = @ \ {uid}, !.running = @ \ {uid}, !.stopping = @ \ {uid}]
  /\ bad' = bad \cup {k \in {"stop"} : (uid=1 /\ cache.high=0) \/ uid=2}
  /\ UNCHANGED <<db,cache,daemon,wire,env,used>>
QueueReport(uid,s) ==
  LET p == [uid |-> uid, status |-> s] IN
  /\ Mode \in {"status","runtime","dedupe"} /\ daemon.up
  /\ (cache.row = uid \/ uid \in docker.created)
  /\ (Mode = "dedupe" => s = "ready")
  /\ (s # "removed" \/ (env.runtime /\ uid \notin docker.created) \/
                        (Mutant = "failed_list_is_empty" /\ ~env.runtime))
  /\ p \notin wire.sent
  /\ wire' = [wire EXCEPT !.report = @ \cup {p}, !.sent = @ \cup {p}]
  /\ bad' = bad \cup {k \in {"runtime"} : s="removed" /\ ~env.runtime}
  /\ UNCHANGED <<db,cache,docker,daemon,env,used>>
ApplyStatus(p) ==
  /\ env.quorum /\ p \in wire.report
  /\ IF (Owns(p.uid) \/ (Mode = "status" /\ Mutant = "prefix_report_names_allocation")) /\
         (p.status # db.status \/ Mutant = "record_every_report")
       THEN /\ db' = [db EXCEPT !.status = p.status, !.events = IF @<2 THEN @+1 ELSE @]
            /\ bad' = bad \cup {k \in {"status"} : ~Owns(p.uid)}
       ELSE UNCHANGED <<db,bad>>
  /\ wire' = [wire EXCEPT !.report = @ \ {p}]
  /\ UNCHANGED <<cache,docker,daemon,env,used>>
DuplicateReport(p) ==
  /\ p \in wire.sent \ wire.report /\ used["duplicate"] < DuplicateBudget
  /\ wire' = [wire EXCEPT !.report = @ \cup {p}]
  /\ Spend("duplicate")
  /\ UNCHANGED <<db,cache,docker,daemon,env,bad>>
FalseSuspicion ==
  /\ Mode \in {"status","quorum"} /\ db.pos=0 /\ env.quorum /\ used["suspect"] < SuspectBudget
  /\ db' = [db EXCEPT !.pos = 1, !.status = "pending", !.events = 0]
  /\ Spend("suspect")
  /\ UNCHANGED <<cache,docker,daemon,wire,env,bad>>
DelayReport(p) ==
  /\ p \in wire.report /\ used["delay"] < DelayBudget /\ Mode = "status"
  /\ Spend("delay")
  /\ UNCHANGED <<db,cache,docker,daemon,wire,env,bad>>

Next ==
  \/ \E c \in Clients : CommitRelease(c) \/ CommitAllocate(c) \/ ApplyForce(c)
  \/ ServeView \/ DelayView \/ DuplicateView \/ ReorderView \/ DeliverHeld \/ DeliverCopy \/ DropDelta
  \/ MachineDaemonCrash \/ MachineDaemonRestart \/ HostReboot \/ PollFailure \/ LoseQuorum \/ Partition \/ Heal
  \/ ElectLeader \/ ContainerExit \/ RuntimeOutage \/ RecoverRuntime
  \/ PullDigest \/ CreateContainer \/ ReadinessProbe \/ AdoptContainer \/ RecordContainer \/ ReconcileStart \/ FalseSuspicion
  \/ \E uid \in Ids : RequestUnlistedStop(uid) \/ StopUnlisted(uid) \/ \E s \in Statuses : QueueReport(uid,s)
  \/ \E p \in Reports : ApplyStatus(p) \/ DuplicateReport(p) \/ DelayReport(p)
Spec == Init /\ [][Next]_vars
LiveSpec == Spec /\ WF_vars(MachineDaemonRestart) /\ WF_vars(ServeView)
                 /\ WF_vars(ReconcileStart) /\ WF_vars(RecoverRuntime)
CON016_ViewNeverRunsReleasedAllocation == bad \cap {"cursor","resurrect"} = {}
CON017_StatusOnlyForCurrentAllocation == "status" \notin bad
FT013_NoConfirmWithoutRuntime == "runtime" \notin bad
FT015_NoStopWithoutCommit == "stop" \notin bad
FT016_ListedContainerRestarted ==
  (<>[](~env.quorum /\ daemon.up /\ env.runtime)) => ((used["exit"]>0 /\ ~Running) ~> Running)
IDM010_RepeatedStatusHasNoEffect == db.events <= 1
REC001_AdoptNeverRestarts == "adopt" \notin bad
REC014_NoDuplicateContainer == "duplicate" \notin bad
REC015_StatelessStartFromCache ==
  (<>[](env.partition /\ daemon.up /\ env.runtime)) => ((used["reboot"]>0 /\ ~Running) ~> Running)
REC016_BootFencing == "fence" \notin bad
REC017_ViewConvergesAfterMismatch == (<>[]Connected) => (cache.corrupt ~> Good)
RES016_NoPhysicalOvercommit == "capacity" \notin bad /\ Cardinality(docker.running)<=1
=============================================================================
