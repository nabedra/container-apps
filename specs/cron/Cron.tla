-------------------------------- MODULE Cron --------------------------------
(***************************************************************************)
(* Crons and jobs of Nabedra Container Apps (plans/1.0.0.md, Architecture,  *)
(* "Protocol rules": Time, Cron pass, Status reports; Contracts:            *)
(* RecordCronOccurrence, RecordJobAttempt, cron_occurrence, job_run).       *)
(* Guarantee G17: each scheduled occurrence has one authoritative run.     *)
(*                                                                         *)
(* Raft is one linearizable log. A proposal travels in a set channel, so   *)
(* it can be delayed and applied again (duplicated); apply re-checks what  *)
(* the proposal assumed. The leader can change at any step; a deposed      *)
(* leader keeps acting on its stale belief until it notices. Time is a     *)
(* model integer; each leader reads its own clock, within MaxDrift of true *)
(* time, and stamps that reading into the entry. apply reads no clock.     *)
(***************************************************************************)
EXTENDS Naturals, Integers, Sequences, FiniteSets

CONSTANTS
    Machines,          \* machines that can lead or run jobs
    Crons,             \* the crons
    Policy,            \* [Crons -> {"allow", "forbid", "replace"}]
    Sched,             \* the scheduled times of every cron (model ticks)
    MaxTime,           \* the last scheduled time considered
    MaxDrift,          \* bound on |leader clock - true time|
    Retries,           \* Job(retries=...): attempts per run = Retries + 1
    MaxPauses,         \* workload: operator pauses
    MaxLeaderChanges,  \* fault: leader change (the old leader stays stale)
    MaxCrashes,        \* fault: a leader daemon crashes (volatile state lost)
    MaxDrifts,         \* fault: a machine's clock moves within the drift bound
    MaxLosses,         \* fault: a machine is lost during a run
    MaxDups,           \* fault: the channel delivers a proposal twice
    Mutant             \* "none" in the baselines

None == "none"
MaxAttempts == Retries + 1
MaxNow == MaxTime + MaxDrift
MaxTerm == 1 + MaxLeaderChanges + MaxCrashes
MaxRuns == Cardinality(Crons) * Cardinality(Sched)
Max(S) == CHOOSE x \in S : \A y \in S : y <= x
Min(S) == CHOOSE x \in S : \A y \in S : x <= y

VARIABLES
    \* time
    now,        \* true time
    skew,       \* [Machines -> -MaxDrift..MaxDrift]: clock(m) = now + skew[m]
    \* Raft and leadership
    leader,     \* the machine Raft has as leader, or None during an election
    term,       \* the current term
    lterm,      \* volatile: term in which m believes it leads, 0 if it does not
    occProps,   \* channel: RecordCronOccurrence proposals
    attProps,   \* channel: RecordJobAttempt proposals
    \* committed state (state.db)
    occ,        \* [Crons -> set of [at, run, clk]]: cron_occurrence; run 0 = skipped
    runs,       \* job_run rows, run id = index
    atts,       \* attempt rows [run, n, m, fin]
    paused,     \* [Crons -> BOOLEAN]
    resume,     \* [Crons -> Int]: the resume cursor stored with the cron
    reachable,  \* [Machines -> BOOLEAN]: committed flag
    \* machines
    up,         \* [Machines -> BOOLEAN]: the machine reaches a voter
    ctr,        \* containers that physically exist: [run, n, m]
    \* fault and workload counters
    lchanges, crashes, drifts, losses, pauses, dups

timeVars == <<now, skew>>
raftVars == <<leader, term, lterm, occProps, attProps>>
stateVars == <<occ, runs, atts, paused, resume, reachable>>
machVars == <<up, ctr>>
countVars == <<lchanges, crashes, drifts, losses, pauses, dups>>
vars == <<timeVars, raftVars, stateVars, machVars, countVars>>

RunRec(c, t, tm) ==
    [cron |-> c, at |-> t, st |-> "pending", att |-> 0, m |-> None, stop |-> FALSE, term |-> tm]

TypeOK ==
    /\ now \in 0..MaxNow
    /\ skew \in [Machines -> -MaxDrift..MaxDrift]
    /\ leader \in Machines \cup {None}
    /\ term \in 0..MaxTerm
    /\ lterm \in [Machines -> 0..MaxTerm]
    /\ \A p \in occProps : p.cron \in Crons /\ p.at \in Sched /\ p.term \in 1..MaxTerm
    /\ \A p \in attProps : p.run \in 1..MaxRuns /\ p.n \in 1..(MaxAttempts + 1)
                           /\ p.m \in Machines /\ p.term \in 1..MaxTerm
    /\ occ \in [Crons -> SUBSET [at : Sched, run : 0..MaxRuns, clk : Int]]
    /\ Len(runs) <= MaxRuns
    /\ \A i \in DOMAIN runs :
         /\ runs[i].cron \in Crons /\ runs[i].at \in Sched
         /\ runs[i].st \in {"pending", "active", "done", "failed", "cancelled"}
         /\ runs[i].att \in 0..(MaxAttempts + 1) /\ runs[i].m \in Machines \cup {None}
         /\ runs[i].stop \in BOOLEAN /\ runs[i].term \in 1..MaxTerm
    /\ \A a \in atts : a.run \in DOMAIN runs /\ a.n \in 1..(MaxAttempts + 1)
                       /\ a.m \in Machines /\ a.fin \in BOOLEAN
    /\ paused \in [Crons -> BOOLEAN]
    /\ resume \in [Crons -> Int]
    /\ reachable \in [Machines -> BOOLEAN]
    /\ up \in [Machines -> BOOLEAN]
    /\ \A x \in ctr : x.run \in DOMAIN runs /\ x.m \in Machines
    /\ lchanges \in 0..MaxLeaderChanges /\ crashes \in 0..MaxCrashes
    /\ drifts \in 0..MaxDrifts /\ losses \in 0..MaxLosses /\ pauses \in 0..MaxPauses
    /\ dups \in 0..MaxDups

Init ==
    /\ now = 0
    /\ skew = [m \in Machines |-> 0]
    /\ leader = None
    /\ term = 0
    /\ lterm = [m \in Machines |-> 0]
    /\ occProps = {}
    /\ attProps = {}
    /\ occ = [c \in Crons |-> {}]
    /\ runs = <<>>
    /\ atts = {}
    /\ paused = [c \in Crons |-> FALSE]
    /\ resume = [c \in Crons |-> 0]
    /\ reachable = [m \in Machines |-> TRUE]
    /\ up = [m \in Machines |-> TRUE]
    /\ ctr = {}
    /\ lchanges = 0 /\ crashes = 0 /\ drifts = 0 /\ losses = 0 /\ pauses = 0 /\ dups = 0

-----------------------------------------------------------------------------
(* Helpers over committed state. *)

Clock(m) == now + skew[m]
\* A clock reading as stamped into an entry. Clamped to 0..MaxTime: every use
\* compares it with scheduled times, so the clamp loses nothing.
Stamp(m) == IF Clock(m) < 0 THEN 0 ELSE IF Clock(m) > MaxTime THEN MaxTime ELSE Clock(m)
RunsOf(c) == {i \in DOMAIN runs : runs[i].cron = c}

\* The cron's cursor: its newest recorded occurrence, or the resume time.
Newest(c) == Max({o.at : o \in occ[c]} \cup {resume[c], 0})

\* A run is running or unknown: it waits for an attempt, has one active, or
\* has an attempt whose end no report has confirmed (its machine may be
\* unreachable and still run it).
Busy(i) ==
    \/ runs[i].st \in {"pending", "active"}
    \/ \E a \in atts : a.run = i /\ ~a.fin

\* Mutant forbid_unknown_not_running: forbid counts an attempt on a machine
\* committed unreachable as not running.
BusyForForbid(i) ==
    IF Mutant = "forbid_unknown_not_running"
    THEN \/ runs[i].st = "pending"
         \/ \E a \in atts : a.run = i /\ ~a.fin /\ reachable[a.m]
    ELSE Busy(i)

\* Mutant retry_off_by_one: the retry bound compares with <= instead of <.
RetryAllowed(k) ==
    IF Mutant = "retry_off_by_one" THEN k <= MaxAttempts ELSE k < MaxAttempts

\* A run needs an attempt: none yet or a failed one to retry, or its current
\* attempt's machine is committed unreachable (C07, "loses its machine").
NeedsAttempt(i) ==
    /\ ~runs[i].stop
    /\ \/ runs[i].st = "pending"
       \/ runs[i].st = "active" /\ ~reachable[runs[i].m]

\* replace: a run starts only once every other run of its cron is confirmed
\* stopped. Mutant replace_no_wait skips the wait.
ReplaceClear(i) ==
    \/ Policy[runs[i].cron] # "replace"
    \/ Mutant = "replace_no_wait"
    \/ \A j \in RunsOf(runs[i].cron) \ {i} : ~Busy(j)

\* The attempt is the one the committed state wants running on machine m.
Current(x) ==
    /\ runs[x.run].st = "active"
    /\ runs[x.run].att = x.n
    /\ runs[x.run].m = x.m
    /\ ~runs[x.run].stop

-----------------------------------------------------------------------------
(* Cron pass on the leader (Protocol rules, "Cron pass"; G17). *)

\* The times the pass may record: the latest scheduled time at or before
\* the leader's clock and after the cron's cursor.
\* Mutant fire_on_exact_tick: only a time equal to the clock.
\* Mutant fire_oldest_missed: the earliest missed time instead of the latest.
DueTimes(l, c) ==
    IF Mutant = "fire_on_exact_tick"
    THEN {s \in Sched : s = Clock(l) /\ s > Newest(c)}
    ELSE {s \in Sched : s <= Clock(l) /\ s > Newest(c)}

PassTime(l, c) ==
    IF Mutant = "fire_oldest_missed" THEN Min(DueTimes(l, c)) ELSE Max(DueTimes(l, c))

\* A leader task proposes one command at a time and waits for its outcome
\* (plan, lead decision of 2026-12-06): the in-memory "proposed" marker is
\* its own proposal still in the channel in its current belief. A crash
\* loses it (lterm resets); a duplicate copy made by the channel is not it.
OccInFlight(l, c) ==
    \E p \in occProps : p.by = l /\ p.cron = c /\ p.term = lterm[l] /\ ~p.dup
AttInFlight(l, i) ==
    \E p \in attProps : p.by = l /\ p.run = i /\ p.term = lterm[l] /\ ~p.dup

CronPass(l, c) ==
    /\ lterm[l] > 0
    /\ ~paused[c]
    /\ ~OccInFlight(l, c)
    /\ DueTimes(l, c) # {}
    /\ occProps' = occProps \cup
         {[cron |-> c, at |-> PassTime(l, c), clk |-> Stamp(l), term |-> lterm[l],
           by |-> l, dup |-> FALSE]}
    /\ UNCHANGED <<timeVars, leader, term, lterm, attProps, stateVars, machVars, countVars>>

\* apply(RecordCronOccurrence): re-checks that the cron is not paused and that
\* the time is after the cursor (which also keeps (cron, scheduled_at) unique).
\* Under forbid with a running or unknown run it records the occurrence as
\* skipped. Under replace it puts a stop intent on the cron's other runs.
\* Mutant apply_ignores_pause: no pause check. Mutant apply_no_recheck: no
\* cursor check.
ApplyRecordCronOccurrence(p) ==
    LET c == p.cron
        t == p.at
        fresh == Len(runs) + 1
        skip == Policy[c] = "forbid" /\ \E i \in RunsOf(c) : BusyForForbid(i)
        Stopped(r) == [r EXCEPT !.stop = TRUE,
                                !.st = IF r.st = "pending" THEN "cancelled" ELSE r.st]
    IN
    /\ p \in occProps
    /\ occProps' = occProps \ {p}
    /\ IF /\ Mutant = "apply_ignores_pause" \/ ~paused[c]
          /\ Mutant = "apply_no_recheck" \/ t > Newest(c)
       THEN IF skip
            THEN /\ occ' = [occ EXCEPT ![c] = @ \cup {[at |-> t, run |-> 0, clk |-> p.clk]}]
                 /\ UNCHANGED runs
            ELSE /\ occ' = [occ EXCEPT ![c] = @ \cup {[at |-> t, run |-> fresh, clk |-> p.clk]}]
                 /\ runs' = [i \in 1..fresh |->
                               IF i = fresh THEN RunRec(c, t, p.term)
                               ELSE IF Policy[c] = "replace" /\ runs[i].cron = c /\ Busy(i)
                                    THEN Stopped(runs[i])
                                    ELSE runs[i]]
       ELSE UNCHANGED <<occ, runs>>   \* rejected: the entry commits as a no-op
    /\ UNCHANGED <<timeVars, leader, term, lterm, attProps, atts, paused, resume, reachable,
                   machVars, countVars>>

-----------------------------------------------------------------------------
(* Job reconciler on the leader: start a recorded run that has no container, *)
(* retry a failed or lost attempt (Cron pass, last sentence; C02, C07).    *)

\* Mutant new_leader_ignores_unstarted: a leader starts only the runs that
\* were recorded in its own term.
StartRun(l, i, m) ==
    /\ lterm[l] > 0
    /\ i \in DOMAIN runs
    /\ ~AttInFlight(l, i)
    /\ NeedsAttempt(i)
    /\ Mutant = "new_leader_ignores_unstarted" => runs[i].term = lterm[l]
    /\ reachable[m]
    /\ attProps' = attProps \cup {[run |-> i, n |-> runs[i].att + 1, m |-> m, term |-> lterm[l],
                                  by |-> l, dup |-> FALSE]}
    /\ UNCHANGED <<timeVars, leader, term, lterm, occProps, stateVars, machVars, countVars>>

\* apply(RecordJobAttempt): re-checks that the run still needs an attempt,
\* that the attempt id is the next one, the retry bound, the machine, and
\* the replace wait. Mutant attempt_id_unchecked: takes the proposal's id.
ApplyRecordJobAttempt(p) ==
    LET i == p.run IN
    /\ p \in attProps
    /\ attProps' = attProps \ {p}
    /\ IF /\ i \in DOMAIN runs
          /\ NeedsAttempt(i)
          /\ IF Mutant = "attempt_id_unchecked" THEN p.n >= 1 ELSE p.n = runs[i].att + 1
          /\ p.n = 1 \/ RetryAllowed(p.n - 1)
          /\ reachable[p.m]
          /\ ReplaceClear(i)
       THEN /\ runs' = [runs EXCEPT ![i].st = "active", ![i].att = p.n, ![i].m = p.m]
            /\ atts' = atts \cup {[run |-> i, n |-> p.n, m |-> p.m, fin |-> FALSE]}
            \* Abstraction (approved): the machine's start of the container is
            \* the same step when the machine reaches a voter; otherwise
            \* StartContainer starts it once the machine is back.
            /\ ctr' = IF up[p.m] THEN ctr \cup {[run |-> i, n |-> p.n, m |-> p.m]} ELSE ctr
       ELSE UNCHANGED <<runs, atts, ctr>>   \* rejected: the entry commits as a no-op
    /\ UNCHANGED <<timeVars, leader, term, lterm, occProps, occ, paused, resume, reachable,
                   up, countVars>>

-----------------------------------------------------------------------------
(* Machine reconciler and status reports (Machine reconciler order, Status  *)
(* reports, Boot fencing).                                                 *)

\* The machine starts the attempt its view lists, once.
StartContainer(m, i) ==
    LET x == [run |-> i, n |-> runs[i].att, m |-> m] IN
    /\ up[m]
    /\ i \in DOMAIN runs
    /\ Current(x)
    /\ x \notin ctr
    /\ \E a \in atts : a.run = i /\ a.n = x.n /\ a.m = m /\ ~a.fin
    /\ ctr' = ctr \cup {x}
    /\ UNCHANGED <<timeVars, raftVars, stateVars, up, countVars>>

\* Abstraction: a container's end and the commit of its status report are one
\* step, taken while the machine reaches a voter. A container on a lost machine
\* keeps running (the worst case for overlap) until the machine is back.
\* apply of the report: the attempt ends; if it is the run's current attempt
\* the run is done, cancelled (stop intent), retried, or failed.
Report(x, res) ==
    LET i == x.run
        a == CHOOSE a \in atts : a.run = i /\ a.n = x.n /\ a.m = x.m /\ ~a.fin
        isCur == runs[i].st = "active" /\ runs[i].att = x.n /\ runs[i].m = x.m
        next == IF res = "ok" THEN "done"
                ELSE IF runs[i].stop THEN "cancelled"
                ELSE IF RetryAllowed(x.n) THEN "pending"
                ELSE "failed"
    IN
    /\ atts' = (atts \ {a}) \cup {[a EXCEPT !.fin = TRUE]}
    /\ runs' = IF isCur THEN [runs EXCEPT ![i].st = next] ELSE runs

\* The job ends: success, or failure (non-zero exit or the job timeout).
ContainerExit(x, res) ==
    /\ x \in ctr
    /\ up[x.m]
    /\ ctr' = ctr \ {x}
    /\ Report(x, res)
    /\ UNCHANGED <<timeVars, raftVars, occ, paused, resume, reachable, up, countVars>>

\* The reconcile pass removes a container its view no longer lists.
StopContainer(x) ==
    /\ x \in ctr
    /\ up[x.m]
    /\ ~Current(x)
    /\ ctr' = ctr \ {x}
    /\ Report(x, "stopped")
    /\ UNCHANGED <<timeVars, raftVars, occ, paused, resume, reachable, up, countVars>>

\* The leader's unreachable timer, within its own term (Unreachable).
MarkUnreachable(m) ==
    /\ leader # None
    /\ lterm[leader] = term
    /\ ~up[m]
    /\ reachable[m]
    /\ reachable' = [reachable EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<timeVars, raftVars, occ, runs, atts, paused, resume, machVars, countVars>>

\* The next contact commits reachable = true.
MarkReachable(m) ==
    /\ up[m]
    /\ ~reachable[m]
    /\ reachable' = [reachable EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<timeVars, raftVars, occ, runs, atts, paused, resume, machVars, countVars>>

-----------------------------------------------------------------------------
(* Operator: pause and resume (Cron pass; C09). Resume stores the resume  *)
(* time, stamped by the proposing leader, as the cron's cursor.            *)

Pause(c) ==
    /\ pauses < MaxPauses
    /\ ~paused[c]
    /\ paused' = [paused EXCEPT ![c] = TRUE]
    /\ pauses' = pauses + 1
    /\ UNCHANGED <<timeVars, raftVars, occ, runs, atts, resume, reachable, machVars,
                   lchanges, crashes, drifts, losses, dups>>

Resume(l, c) ==
    /\ lterm[l] > 0
    /\ paused[c]
    /\ paused' = [paused EXCEPT ![c] = FALSE]
    /\ resume' = [resume EXCEPT ![c] = Stamp(l)]
    /\ UNCHANGED <<timeVars, raftVars, occ, runs, atts, reachable, machVars, countVars>>

-----------------------------------------------------------------------------
(* Leadership (OpenRaft, not re-modelled). *)

\* The election timer: a machine that reaches the others becomes leader.
Elect(n) ==
    /\ leader = None
    /\ up[n]
    /\ term < MaxTerm
    /\ leader' = n
    /\ term' = term + 1
    /\ lterm' = [lterm EXCEPT ![n] = term + 1]
    /\ UNCHANGED <<timeVars, occProps, attProps, stateVars, machVars, countVars>>

\* Abstraction (approved by the lead): no "notices it was deposed" step. A
\* deposed leader keeps acting on its stale state until it crashes; for
\* safety that is a superset, and the step had no fairness.

\* The model clock advances.
Tick ==
    /\ now < MaxNow
    /\ now' = now + 1
    /\ UNCHANGED <<skew, raftVars, stateVars, machVars, countVars>>

-----------------------------------------------------------------------------
(* Faults, each with a budget. *)

\* Leader change, also in the middle of a fire: proposals in flight may or
\* may not commit later; the old leader keeps its belief until it notices.
LeaderChange ==
    /\ leader # None
    /\ lchanges < MaxLeaderChanges
    /\ leader' = None
    /\ lchanges' = lchanges + 1
    /\ UNCHANGED <<timeVars, term, lterm, occProps, attProps, stateVars, machVars,
                   crashes, drifts, losses, pauses, dups>>

\* A leader daemon crashes, for instance between the commit of an occurrence
\* and the start of its container. It loses its volatile state; containers
\* keep running.
Crash(m) ==
    /\ lterm[m] > 0
    /\ crashes < MaxCrashes
    /\ lterm' = [lterm EXCEPT ![m] = 0]
    /\ leader' = IF leader = m THEN None ELSE leader
    /\ crashes' = crashes + 1
    /\ UNCHANGED <<timeVars, term, occProps, attProps, stateVars, machVars,
                   lchanges, drifts, losses, pauses, dups>>

\* The channel delivers a proposal twice: a copy that apply may take again,
\* before or after the original.
DuplicateOcc(p) ==
    /\ dups < MaxDups
    /\ ~p.dup
    /\ occProps' = occProps \cup {[p EXCEPT !.dup = TRUE]}
    /\ dups' = dups + 1
    /\ UNCHANGED <<timeVars, leader, term, lterm, attProps, stateVars, machVars,
                   lchanges, crashes, drifts, losses, pauses>>

DuplicateAtt(p) ==
    /\ dups < MaxDups
    /\ ~p.dup
    /\ attProps' = attProps \cup {[p EXCEPT !.dup = TRUE]}
    /\ dups' = dups + 1
    /\ UNCHANGED <<timeVars, leader, term, lterm, occProps, stateVars, machVars,
                   lchanges, crashes, drifts, losses, pauses>>

\* A machine's clock moves, within the drift bound.
ClockDrift(m, d) ==
    /\ drifts < MaxDrifts
    /\ d # skew[m]
    /\ skew' = [skew EXCEPT ![m] = d]
    /\ drifts' = drifts + 1
    /\ UNCHANGED <<now, raftVars, stateVars, machVars, lchanges, crashes, losses, pauses, dups>>

\* A machine is lost during a run: it stops reaching the voters. Its
\* containers may keep running (partition) or end (ContainerExit).
MachineLoss(m) ==
    /\ up[m]
    /\ losses < MaxLosses
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ losses' = losses + 1
    /\ UNCHANGED <<timeVars, raftVars, stateVars, ctr,
                   lchanges, crashes, drifts, pauses, dups>>

\* The lost machine comes back (healing: no fairness).
MachineReturn(m) ==
    /\ ~up[m]
    /\ up' = [up EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<timeVars, raftVars, stateVars, ctr, countVars>>

\* Time is over and nothing is left to do but stutter (terminal step, so
\* deadlock checking stays on).
Done ==
    /\ now = MaxNow
    /\ UNCHANGED vars

-----------------------------------------------------------------------------

CommitOcc(c) == \E p \in occProps : p.cron = c /\ p.term = term /\ ApplyRecordCronOccurrence(p)
CommitAtt(i) == \E p \in attProps : p.run = i /\ p.term = term /\ ApplyRecordJobAttempt(p)

Next ==
    \/ \E l \in Machines, c \in Crons : CronPass(l, c) \/ Resume(l, c)
    \/ \E p \in occProps : ApplyRecordCronOccurrence(p)
    \/ \E l \in Machines, i \in DOMAIN runs, m \in Machines : StartRun(l, i, m)
    \/ \E p \in attProps : ApplyRecordJobAttempt(p)
    \/ \E m \in Machines, i \in DOMAIN runs : StartContainer(m, i)
    \/ \E x \in ctr, res \in {"ok", "failed"} : ContainerExit(x, res)
    \/ \E x \in ctr : StopContainer(x)
    \/ \E m \in Machines : MarkUnreachable(m) \/ MarkReachable(m)
    \/ \E c \in Crons : Pause(c)
    \/ \E n \in Machines : Elect(n) \/ Crash(n) \/ MachineLoss(n)
                           \/ MachineReturn(n)
    \/ \E m \in Machines, d \in -MaxDrift..MaxDrift : ClockDrift(m, d)
    \/ LeaderChange
    \/ \E p \in occProps : DuplicateOcc(p)
    \/ \E p \in attProps : DuplicateAtt(p)
    \/ Tick
    \/ Done

Spec == Init /\ [][Next]_vars

\* Fairness, one mechanism per conjunct (plan, "Frozen check set", row C04):
Fairness ==
    \* the leader's cron pass (schedule timer)
    /\ \A l \in Machines, c \in Crons : WF_vars(CronPass(l, c))
    \* commit of the current leader's occurrence proposal; the cron pass ends
    \* when its entry commits (OpenRaft, while a quorum exists)
    /\ \A c \in Crons : WF_vars(CommitOcc(c))
    \* the job reconciler starting a recorded run that has no container
    \* (cluster reconciler loop), and the commit of its attempt
    /\ \A l \in Machines, i \in 1..MaxRuns : WF_vars(\E m \in Machines : StartRun(l, i, m))
    /\ \A i \in 1..MaxRuns : WF_vars(CommitAtt(i))
    \* election timer
    /\ WF_vars(\E n \in Machines : Elect(n))
    \* the model clock advancing
    /\ WF_vars(Tick)

LiveSpec == Spec /\ Fairness

-----------------------------------------------------------------------------
(* Properties. *)

\* G17 (C02, C03, C04): each occurrence (cron, scheduled_at) has at most one
\* run record.
G17_OneRunPerOccurrence ==
    \A c \in Crons, t \in Sched :
        Cardinality({i \in DOMAIN runs : runs[i].cron = c /\ runs[i].at = t}) <= 1

\* C05: two runs of a forbid cron never have containers at the same time; an
\* unknown run counts as running.
ForbidNeverOverlaps ==
    \A x, y \in ctr :
        (Policy[runs[x.run].cron] = "forbid" /\ runs[x.run].cron = runs[y.run].cron)
            => x.run = y.run

\* C06: under replace the previous run is stopped before the next one starts.
ReplaceStopsBeforeStart ==
    \A x, y \in ctr :
        (Policy[runs[x.run].cron] = "replace" /\ runs[x.run].cron = runs[y.run].cron)
            => x.run = y.run

\* C07: attempt ids are distinct.
AttemptIdsDistinct ==
    \A a, b \in atts : (a.run = b.run /\ a.n = b.n) => a = b

\* C07: at most Retries + 1 attempts per run.
AttemptsBounded ==
    \A a \in atts : a.n <= MaxAttempts

\* C08: a recorded occurrence is the latest scheduled time at or before the
\* clock stamped with it: of the times missed in an outage, at most one runs.
CatchUpAtMostOne ==
    \A c \in Crons : \A o \in occ[c] : ~\E s \in Sched : o.at < s /\ s <= o.clk

\* C09: nothing is recorded while a cron is paused, and nothing at or before
\* its resume cursor is recorded after (no backfill).
NoOccurrenceWhilePaused ==
    [][\A c \in Crons :
         /\ paused[c] => occ'[c] = occ[c]
         /\ \A o \in occ'[c] \ occ[c] : o.at > resume[c]]_vars

\* C04 (and the second half of C02): every occurrence that comes due while its
\* cron is not paused is resolved: recorded and started (an attempt
\* committed), recorded as skipped (forbid), stopped by replace, or skipped by
\* the missed-run rule or the resume cursor, or the cron is paused.
Due(c, t) == now >= t /\ ~paused[c] /\ t > Newest(c)

Resolved(c, t) ==
    IF \E o \in occ[c] : o.at = t
    THEN \E o \in occ[c] : o.at = t /\ (o.run = 0 \/ runs[o.run].att >= 1 \/ runs[o.run].stop)
    ELSE Newest(c) > t \/ paused[c]

\* No fault the row needs is active: some machine is up and reachable to run it.
Healthy == \E m \in Machines : up[m] /\ reachable[m]

DueOccurrenceEventuallyRuns ==
    \A c \in Crons, t \in Sched :
        (Due(c, t) /\ Healthy) ~> (Resolved(c, t) \/ ~Healthy)

-----------------------------------------------------------------------------
(* Witness goals. *)

\* C01: an occurrence comes due, runs, and completes.
OccurrenceCompleted == \E i \in DOMAIN runs : runs[i].st = "done"
NotOccurrenceCompleted == ~OccurrenceCompleted

=============================================================================
