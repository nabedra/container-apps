----------------------------- MODULE Allocation -----------------------------
(***************************************************************************)
(* Allocation: scheduling, validation inside `apply`, view sync with       *)
(* cursors, the machine reconciler with container adoption, rolling        *)
(* update, reallocation after unreachable, drain and forced removal.       *)
(* Plan: plans/1.0.0.md, Architecture ("Writes", "Scheduling", "Machine    *)
(* reconciler", "Failure handling", "Instances") and Protocol rules        *)
(* (Machine state, Unreachable, Release, Machine reconciler order, Start   *)
(* failure, Boot fencing, Status reports). Register rows A01-A18.          *)
(*                                                                         *)
(* Raft is one linearizable log: every commit is one atomic step that      *)
(* needs `quorum`. The leader is abstract; a leader change leaves a        *)
(* deposed leader (`stale`) that keeps proposing from its stale index      *)
(* until it notices. Proposals that are delayed or duplicated sit in the   *)
(* `late` slot; everything they assume is re-checked inside apply.         *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Machines,           \* the machines (each also hosts the abstract Raft group)
    Cap,                \* [Machines -> Nat]: allocatable slots per machine
    Inst,               \* the instances (pod ordinals) of the workload
    Pod, App, Iso,      \* [Inst -> pod], [Inst -> app], [Inst -> {"shared","app","pod"}]
    Stateful,           \* [Inst -> BOOLEAN]: has a pod-scoped persistent volume
    Deps,               \* [Inst -> SUBSET Inst]: depends_on
    Scalable,           \* instances a scale down then up may remove and re-add
    MaxGen,             \* generations a rolling update may reach
    MaxScale,           \* workload: scale steps (down, then up)
    MaxTagPush,         \* workload: the registry tag moves
    MaxOperator,        \* workload: cordon, drain or leave
    MaxForce,           \* workload: `nca machine leave --force`
    MaxLeaderChanges,   \* fault: leader change with a stale old leader
    MaxCrashes,         \* fault: machine (daemon or host) crash, then restart
    MaxPartitions,      \* fault: a machine cut off from the voters
    MaxDelays,          \* fault: a delayed message (an Allocate proposal or a view response)
    MaxDups,            \* fault: a duplicated proposal or status report
    MaxFalseSuspicions, \* fault: the leader's timer fires for a live machine
    MaxStartFailures,   \* fault: a container fails to pull or start
    MaxQuorumLosses,    \* fault: quorum lost (no commit)
    Mutant

Pods == {Pod[i] : i \in Inst}
Gens == 1..MaxGen
Digests == 0..(1 + MaxTagPush)          \* 0: no digest yet for that generation
InstOf(p) == {i \in Inst : Pod[i] = p}
DepTargets == UNION {Deps[i] : i \in Inst}
Pairs == Inst \X Gens

Rows == [i : Inst, g : Gens, m : Machines, st : {"active", "stopping"},
         rs : {"none", "running", "failed"}]
VRows == [i : Inst, g : Gens, st : {"active", "stopping"}]
Views == [rows : SUBSET VRows, ready : SUBSET DepTargets]
EmptyView == [rows |-> {}, ready |-> {}]
Ctrs == [i : Inst, g : Gens, d : Digests, on : BOOLEAN]
Reports == [i : Inst, g : Gens, m : Machines, s : {"running", "failed", "removed"}, old : BOOLEAN]
Props == [i : Inst, m : Machines, g : Gens]
AnyM == CHOOSE m \in Machines : TRUE
NoLV == [m |-> AnyM, v |-> EmptyView, newer |-> FALSE, full |-> FALSE]
Budgets == {"lc", "crash", "part", "delay", "dup", "fs", "sf", "ql",
            "op", "force", "scale", "push"}

VARIABLES
    \* committed state (state.db), changed only by apply
    alloc,      \* allocation rows; a row keeps its reservation until deleted
    reach,      \* committed `reachable` flag per machine
    mst,        \* operator state: active, cordoned, draining, leaving, removed
    desired,    \* instance wanted (scale)
    gen,        \* current generation per pod
    gdig,       \* digest fixed for each generation of each pod
    capEv,      \* capacity.required events in the current shortage of an instance
    \* leader volatile state
    stale,      \* a deposed leader is still acting on its stale index
    proposed,   \* instances the current leader has a proposal in flight for
    quorum,     \* a quorum of voters exists
    \* channels
    late,       \* delayed (and possibly duplicated) Allocate proposals, at most one
    rep,        \* status reports in flight to a voter (set: delayed, reordered)
    lateView,   \* one view response delivered late, possibly again
    \* machines
    up,         \* the daemon is running
    part,       \* the machine cannot reach the voters
    gone,       \* answered `gone`: removed its containers and stopped
    fenced,     \* volatile: booted, no voter has confirmed its view yet
    view,       \* local.db: the cached view at the machine's cursor
    ctr,        \* Docker: nca containers per machine (labels i, g; digest; running)
    pend,       \* volatile: failed starts waiting for their backoff
    \* environment
    tag,        \* the registry tag's current digest per pod
    used,       \* budgets spent
    \* ghosts
    relSeen,    \* pairs the machine's view has seen released (cursor reached the release)
    everReady   \* instances ever committed Running

cvars == <<alloc, reach, mst, desired, gen, gdig, capEv>>
lvars == <<stale, proposed, quorum>>
chvars == <<late, rep, lateView>>
mvars == <<up, part, gone, fenced, view, ctr, pend>>
evars == <<tag, used>>
gvars == <<relSeen, everReady>>
vars == <<cvars, lvars, chvars, mvars, evars, gvars>>

Spend(k) == used' = [used EXCEPT ![k] = @ + 1]
Can(k, max) == used[k] < max

TypeOK ==
    /\ alloc \subseteq Rows
    /\ reach \in [Machines -> BOOLEAN]
    /\ mst \in [Machines -> {"active", "cordoned", "draining", "leaving", "removed"}]
    /\ desired \in [Inst -> BOOLEAN]
    /\ gen \in [Pods -> Gens]
    /\ gdig \in [Pods -> [Gens -> Digests]]
    /\ capEv \in [Inst -> 0..2]
    /\ stale \in BOOLEAN
    /\ proposed \subseteq Inst
    /\ quorum \in BOOLEAN
    /\ late \subseteq Props /\ Cardinality(late) <= 1
    /\ rep \subseteq Reports
    /\ lateView \in [m : Machines, v : Views, newer : BOOLEAN, full : BOOLEAN]
    /\ up \in [Machines -> BOOLEAN]
    /\ part \in [Machines -> BOOLEAN]
    /\ gone \in [Machines -> BOOLEAN]
    /\ fenced \in [Machines -> BOOLEAN]
    /\ view \in [Machines -> Views]
    /\ ctr \in [Machines -> SUBSET Ctrs]
    /\ pend \in [Machines -> SUBSET Pairs]
    /\ tag \in [Pods -> Digests]
    /\ used \in [Budgets -> Nat]
    /\ relSeen \in [Machines -> SUBSET Pairs]
    /\ everReady \subseteq Inst

Init ==
    /\ alloc = {}
    /\ reach = [m \in Machines |-> TRUE]
    /\ mst = [m \in Machines |-> "active"]
    /\ desired = [i \in Inst |-> TRUE]
    /\ gen = [p \in Pods |-> 1]
    /\ gdig = [p \in Pods |-> [g \in Gens |-> IF g = 1 THEN 1 ELSE 0]]
    /\ capEv = [i \in Inst |-> 0]
    /\ stale = FALSE
    /\ proposed = {}
    /\ quorum = TRUE
    /\ late = {}
    /\ rep = {}
    /\ lateView = NoLV
    /\ up = [m \in Machines |-> TRUE]
    /\ part = [m \in Machines |-> FALSE]
    /\ gone = [m \in Machines |-> FALSE]
    /\ fenced = [m \in Machines |-> FALSE]
    /\ view = [m \in Machines |-> EmptyView]
    /\ ctr = [m \in Machines |-> {}]
    /\ pend = [m \in Machines |-> {}]
    /\ tag = [p \in Pods |-> 1]
    /\ used = [k \in Budgets |-> 0]
    /\ relSeen = [m \in Machines |-> {}]
    /\ everReady = {}

-----------------------------------------------------------------------------
(* Helpers over the committed state.                                       *)

RowsOf(i) == {r \in alloc : r.i = i}
RowsOn(m) == {r \in alloc : r.m = m}
Load(m) == Cardinality(RowsOn(m))
HasRow(i, g) == \E r \in alloc : r.i = i /\ r.g = g
ActiveRow(i, g, m) == \E r \in alloc : r.i = i /\ r.g = g /\ r.m = m /\ r.st = "active"
RunningAt(i, g) == \E r \in alloc : r.i = i /\ r.g = g /\ r.st = "active" /\ r.rs = "running"
\* Machine state rule: only an Active, reachable machine is eligible.
Eligible(m) == mst[m] = "active" /\ reach[m]
Compatible(a, b) ==
    /\ (Iso[a] = "app" \/ Iso[b] = "app") => App[a] = App[b]
    /\ (Iso[a] = "pod" \/ Iso[b] = "pod") => Pod[a] = Pod[b]
IsoOK(i, m) == \A r \in RowsOn(m) : Compatible(i, r.i)
Contactable(m) == up[m] /\ ~part[m] /\ ~gone[m]
Min2(n) == IF n > 2 THEN 2 ELSE n

-----------------------------------------------------------------------------
(* Writes: validation inside apply (Architecture "Writes"; G04, G05, G06). *)

\* apply(Allocate{i, m, g}) re-checks everything the proposer assumed.
Valid(i, m, g) ==
    /\ desired[i]
    /\ g = gen[Pod[i]]
    /\ Mutant = "no_owner_check_in_apply" \/ ~\E r \in RowsOf(i) : r.g = g \/ Stateful[i]
    /\ Mutant = "no_eligibility_check_in_apply" \/ Eligible(m)
    /\ Mutant = "no_capacity_check_in_apply" \/ Load(m) < Cap[m]
    /\ Mutant = "no_isolation_check_in_apply" \/ IsoOK(i, m)

\* Design fix (prefix_report_names_allocation): a status report carries the
\* cursor of the view it was made from, and apply ignores a report made
\* before the allocation it would match was committed. In the model, the
\* reports in flight for (i, g, m) when Allocate(i, m, g) commits are marked old.
AddRow(i, m, g) ==
    /\ alloc' = alloc \cup {[i |-> i, g |-> g, m |-> m, st |-> "active", rs |-> "none"]}
    /\ rep' = {IF x.i = i /\ x.g = g /\ x.m = m THEN [x EXCEPT !.old = TRUE] ELSE x : x \in rep}
    /\ capEv' = [capEv EXCEPT ![i] = 0]
    /\ relSeen' = [relSeen EXCEPT ![m] = @ \ {<<i, g>>}]

\* A stateless instance surges by one: only one instance of a pod may hold
\* two generations at once.
SurgeFree(i) ==
    Mutant = "surge_all" \/ \A j \in InstOf(Pod[i]) \ {i} : Cardinality(RowsOf(j)) <= 1

\* The scheduler's (and the cluster reconciler's) idea of what needs a slot.
NeedsAlloc(i) ==
    /\ desired[i]
    /\ ~HasRow(i, gen[Pod[i]])
    /\ Stateful[i] => RowsOf(i) = {}
    /\ (~Stateful[i] /\ RowsOf(i) # {}) => SurgeFree(i)

FreshTarget(i, m) == Eligible(m) /\ Load(m) < Cap[m] /\ IsoOK(i, m)

ApplyShortage(i) ==
    capEv' = [capEv EXCEPT ![i] = IF @ = 0 \/ Mutant = "no_shortage_dedupe" THEN Min2(@ + 1) ELSE @]

-----------------------------------------------------------------------------
(* Scheduler on the leader (Architecture "Scheduling"; A02, A03, A11, A12) *)

\* Scheduler pass: filter, score, propose Allocate; committed now.
Schedule(i, m) ==
    /\ quorum
    /\ i \notin proposed
    /\ NeedsAlloc(i)
    /\ FreshTarget(i, m)
    /\ Valid(i, m, gen[Pod[i]])
    /\ AddRow(i, m, gen[Pod[i]])
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, lvars, late, lateView, mvars, evars, everReady>>

\* The same proposal, delayed in the log pipeline (fault).
ScheduleDelayed(i, m) ==
    /\ i \notin proposed
    /\ NeedsAlloc(i)
    /\ FreshTarget(i, m)
    /\ late = {}
    /\ Can("delay", MaxDelays)
    /\ late' = {[i |-> i, m |-> m, g |-> gen[Pod[i]]]}
    /\ proposed' = proposed \cup {i}
    /\ Spend("delay")
    /\ UNCHANGED <<cvars, stale, quorum, rep, lateView, mvars, tag, gvars>>

\* No eligible machine: the instance stays Pending, one capacity.required event.
Shortage(i) ==
    /\ quorum
    /\ i \notin proposed
    /\ NeedsAlloc(i)
    /\ ~\E m \in Machines : FreshTarget(i, m)
    /\ capEv[i] = 0
    /\ ApplyShortage(i)
    /\ UNCHANGED <<alloc, reach, mst, desired, gen, gdig, lvars, chvars, mvars, evars, gvars>>

\* The deposed leader proposes from its stale index: an Allocate for any
\* instance onto any machine (eligible or not in the committed state). It
\* commits only if valid. Next passes the current generation; an older one
\* reaches apply through the delayed slot.
StalePropose(i, m, g) ==
    /\ stale
    /\ quorum
    /\ g \in 1..gen[Pod[i]]
    /\ Valid(i, m, g)
    /\ AddRow(i, m, g)
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, lvars, late, lateView, mvars, evars, everReady>>

StaleShortage(i) ==
    /\ stale
    /\ quorum
    /\ desired[i] /\ ~HasRow(i, gen[Pod[i]])
    /\ ApplyShortage(i)
    /\ UNCHANGED <<alloc, reach, mst, desired, gen, gdig, lvars, chvars, mvars, evars, gvars>>

\* A delayed proposal commits; it may stay in the slot as a duplicate (fault).
DeliverLate ==
    /\ quorum
    /\ late # {}
    /\ \E p \in late, keep \in BOOLEAN :
        /\ keep => Can("dup", MaxDups)
        /\ late' = IF keep THEN late ELSE {}
        /\ used' = IF keep THEN [used EXCEPT !["dup"] = @ + 1] ELSE used
        /\ IF Valid(p.i, p.m, p.g)
             THEN AddRow(p.i, p.m, p.g)
             ELSE UNCHANGED <<alloc, capEv, relSeen, rep>>
        \* The leader learns the outcome and may propose again after a reject.
        /\ proposed' = IF Valid(p.i, p.m, p.g) \/ Mutant # "no_repropose_after_reject"
                       THEN proposed \ {p.i} ELSE proposed
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, stale, quorum, lateView,
                   mvars, tag, everReady>>

-----------------------------------------------------------------------------
(* Cluster reconciler on the leader (Release, Failure handling, rolling    *)
(* update, drain; G04, G07, A08, A13, A15, A17).                           *)

InTransition(j) ==
    /\ desired[j]
    /\ ~RunningAt(j, gen[Pod[j]])
    /\ ~\E r \in RowsOf(j) : r.g < gen[Pod[j]] /\ r.st = "active"

NeedsRelease(r) ==
    \/ ~desired[r.i]
    \/ mst[r.m] \in {"draining", "leaving"}
    \/ /\ r.g < gen[Pod[r.i]] /\ ~Stateful[r.i]
       /\ RunningAt(r.i, gen[Pod[r.i]])                  \* surge: the new one runs first
    \/ /\ r.g < gen[Pod[r.i]] /\ Stateful[r.i]
       /\ \A j \in InstOf(Pod[r.i]) \ {r.i} : ~InTransition(j)   \* in place, one at a time

\* Release rule: commit a stop intent; the row keeps owner and reservation.
ReleaseInstance(r) ==
    /\ quorum
    /\ r \in alloc
    /\ r.st = "active"
    /\ NeedsRelease(r)
    /\ alloc' = (alloc \ {r}) \cup {[r EXCEPT !.st = "stopping"]}
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, capEv, lvars, chvars, mvars, evars, gvars>>

\* Failure handling: a stateless instance on a machine committed unreachable
\* is deleted without the removal report and scheduled again.
Reallocate(r) ==
    /\ quorum
    /\ r \in alloc
    /\ ~Stateful[r.i]
    /\ IF Mutant = "realloc_on_hint" THEN ~Contactable(r.m) ELSE ~reach[r.m]
    /\ Mutant = "reallocate_only_running" => r.rs = "running"
    /\ alloc' = alloc \ {r}
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, capEv, lvars, chvars, mvars, evars, gvars>>

\* Status reports rule: apply ignores a report whose generation or machine
\* is not the current allocation's; a repeat changes nothing. A `removed`
\* report deletes a stopping row (the confirmed release).
Matches(r, p) ==
    IF Mutant = "status_by_instance" /\ p.s # "removed"
    THEN r.i = p.i /\ r.st = "active"
    ELSE /\ r.i = p.i /\ r.g = p.g /\ r.m = p.m
         /\ ~p.old \/ Mutant = "prefix_report_names_allocation"

ApplyReport(p) ==
    /\ quorum
    /\ p \in rep
    /\ LET match == {r \in alloc : Matches(r, p)} IN
        /\ alloc' = IF p.s = "removed"
                    THEN alloc \ {r \in match : r.st = "stopping"}
                    ELSE (alloc \ match) \cup {[r EXCEPT !.rs = p.s] : r \in match}
        /\ everReady' = IF p.s = "running" /\ match # {} THEN everReady \cup {p.i} ELSE everReady
    /\ \E keep \in BOOLEAN :
        /\ keep => Can("dup", MaxDups)
        /\ rep' = IF keep THEN rep ELSE rep \ {p}
        /\ used' = IF keep THEN [used EXCEPT !["dup"] = @ + 1] ELSE used
    /\ UNCHANGED <<reach, mst, desired, gen, gdig, capEv, lvars, late, lateView, mvars, tag, relSeen>>

-----------------------------------------------------------------------------
(* Unreachable rule: timers in the leader's memory, measured within its     *)
(* term; failure handling acts only on the committed flag (A17).           *)

\* The leader's 60 s timer for a silent machine fires and it commits
\* reachable = false. The timer runs within one leader's term, so a leader
\* change only restarts it; the timer and its commit are one step here.
CommitUnreachable(m) ==
    /\ quorum
    /\ reach[m]
    /\ mst[m] # "removed"
    /\ ~Contactable(m)
    /\ reach' = [reach EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<alloc, mst, desired, gen, gdig, capEv, lvars, chvars, mvars, evars, gvars>>

\* Fault: the timer (or a SWIM hint) fires for a machine that is alive.
FalseSuspect(m) ==
    /\ quorum
    /\ reach[m]
    /\ mst[m] # "removed"
    /\ Contactable(m)
    /\ Can("fs", MaxFalseSuspicions)
    /\ reach' = [reach EXCEPT ![m] = FALSE]
    /\ Spend("fs")
    /\ UNCHANGED <<alloc, mst, desired, gen, gdig, capEv, lvars, chvars, mvars, tag, gvars>>

\* The next contact commits reachable = true.
HearFrom(m) ==
    /\ quorum
    /\ Contactable(m)
    /\ ~reach[m]
    /\ mst[m] # "removed"
    /\ reach' = [reach EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<alloc, mst, desired, gen, gdig, capEv, lvars, chvars, mvars, evars, gvars>>

\* Fault: leader change. The old leader keeps acting on its stale index; the
\* new one starts every timer from zero and has nothing in flight.
LeaderChange ==
    /\ Can("lc", MaxLeaderChanges)
    /\ stale' = TRUE
    /\ proposed' = {}
    /\ Spend("lc")
    /\ UNCHANGED <<cvars, quorum, chvars, mvars, tag, gvars>>

\* The deposed leader notices (heartbeat timeout) and stops acting.
NoticeDeposed ==
    /\ stale
    /\ stale' = FALSE
    /\ UNCHANGED <<cvars, proposed, quorum, chvars, mvars, evars, gvars>>

LoseQuorum ==
    /\ quorum
    /\ Can("ql", MaxQuorumLosses)
    /\ quorum' = FALSE
    /\ Spend("ql")
    /\ UNCHANGED <<cvars, stale, proposed, chvars, mvars, tag, gvars>>

RegainQuorum ==
    /\ ~quorum
    /\ quorum' = TRUE
    /\ UNCHANGED <<cvars, stale, proposed, chvars, mvars, evars, gvars>>

-----------------------------------------------------------------------------
(* Clients and the operator (rolling update, scale, Machine state, forced  *)
(* removal; A03, A08, A13).                                                *)

\* Scale down commits the stop intent of the instance's rows in the same entry.
ScaleDown(i) ==
    /\ quorum
    /\ i \in Scalable
    /\ desired[i]
    /\ Can("scale", MaxScale)
    /\ desired' = [desired EXCEPT ![i] = FALSE]
    /\ alloc' = {IF r.i = i THEN [r EXCEPT !.st = "stopping"] ELSE r : r \in alloc}
    /\ Spend("scale")
    /\ UNCHANGED <<reach, mst, gen, gdig, capEv, lvars, chvars, mvars, tag, gvars>>

ScaleUp(i) ==
    /\ quorum
    /\ i \in Scalable
    /\ ~desired[i]
    /\ Can("scale", MaxScale)
    /\ desired' = [desired EXCEPT ![i] = TRUE]
    /\ Spend("scale")
    /\ UNCHANGED <<alloc, reach, mst, gen, gdig, capEv, lvars, chvars, mvars, tag, gvars>>

\* A rolling update commits a new generation; the leader stamps the digest
\* the tag resolves to now, and the generation keeps it (G22).
Update(p) ==
    /\ quorum
    /\ gen[p] < MaxGen
    /\ gen' = [gen EXCEPT ![p] = @ + 1]
    /\ gdig' = [gdig EXCEPT ![p][gen[p] + 1] = tag[p]]
    /\ UNCHANGED <<alloc, reach, mst, desired, capEv, lvars, chvars, mvars, evars, gvars>>

\* Environment: someone pushes the tag to a new image.
PushTag(p) ==
    /\ Can("push", MaxTagPush)
    /\ tag' = [tag EXCEPT ![p] = @ + 1]
    /\ Spend("push")
    /\ UNCHANGED <<cvars, lvars, chvars, mvars, gvars>>

SetMachineState(m, s) ==
    /\ quorum
    /\ Can("op", MaxOperator)
    /\ mst[m] = "active"
    /\ mst' = [mst EXCEPT ![m] = s]
    /\ Spend("op")
    /\ UNCHANGED <<alloc, reach, desired, gen, gdig, capEv, lvars, chvars, mvars, tag, gvars>>

\* Operator assumption (A08): leave --force only when the machine is down
\* and its containers are stopped.
ForceOnlyWhenStopped(m) == ~up[m] /\ ~\E c \in ctr[m] : c.on

RemoveMachine(m) ==
    /\ quorum
    /\ Can("force", MaxForce)
    /\ mst[m] # "removed"
    /\ Mutant = "force_while_running" \/ ForceOnlyWhenStopped(m)
    /\ mst' = [mst EXCEPT ![m] = "removed"]
    /\ alloc' = IF Mutant = "force_keeps_rows" THEN alloc ELSE alloc \ RowsOn(m)
    /\ Spend("force")
    /\ UNCHANGED <<reach, desired, gen, gdig, capEv, lvars, chvars, mvars, tag, gvars>>

-----------------------------------------------------------------------------
(* View sync (Architecture "Every other machine"; A09, A10).               *)

Slice(m) ==
    [rows |-> {[i |-> r.i, g |-> r.g, st |-> r.st] : r \in RowsOn(m)},
     ready |-> {d \in DepTargets : \E r \in alloc : r.i = d /\ r.st = "active" /\ r.rs = "running"}]

\* What the voter's answer makes the view.
NewView(m) == IF Mutant = "clear_view_without_quorum" /\ ~quorum THEN EmptyView ELSE Slice(m)

\* Machine reconciler order: each pass first removes every nca container its
\* view v does not list.
ToRemoveV(m, v) ==
    {c \in ctr[m] :
        /\ [i |-> c.i, g |-> c.g, st |-> "active"] \notin v.rows
        /\ Mutant = "keep_unlisted_containers" => [i |-> c.i, g |-> c.g, st |-> "stopping"] \in v.rows}
ToRemove(m) == ToRemoveV(m, view[m])

\* Stopping allocations of view v with no container left: reported removed
\* (resent until a voter acknowledges it committed).
RemovedReports(m, v, left) ==
    {[i |-> x.i, g |-> x.g, m |-> m, s |-> "removed", old |-> FALSE] :
        x \in {y \in v.rows : y.st = "stopping" /\ ~\E c \in left : c.i = y.i /\ c.g = y.g}}

ActivePairs(v) == {<<r.i, r.g>> : r \in {x \in v.rows : x.st = "active"}}

\* Long-poll answered with the delta up to the voter's committed index, and
\* the removal half of the reconcile pass it wakes, in one step. A voter
\* confirms the view, which ends boot fencing.
ServeView(m) ==
    /\ Contactable(m)
    /\ mst[m] # "removed"
    /\ view[m] # NewView(m) \/ fenced[m]
    /\ LET v == NewView(m)
           left == ctr[m] \ ToRemoveV(m, v) IN
        /\ view' = [view EXCEPT ![m] = v]
        /\ ctr' = [ctr EXCEPT ![m] = left]
        /\ rep' = rep \cup RemovedReports(m, v, left)
    /\ fenced' = [fenced EXCEPT ![m] = FALSE]
    /\ relSeen' = [relSeen EXCEPT ![m] =
                     (@ \ ActivePairs(Slice(m))) \cup (ActivePairs(view[m]) \ ActivePairs(Slice(m)))]
    /\ lateView' = IF lateView.m = m THEN [lateView EXCEPT !.newer = FALSE] ELSE lateView
    /\ UNCHANGED <<cvars, lvars, late, up, part, gone, pend, evars, everReady>>

\* Boot fencing: a removed machine is answered `gone`, removes all its nca
\* containers and stops.
AnswerGone(m) ==
    /\ Contactable(m)
    /\ mst[m] = "removed"
    /\ gone' = [gone EXCEPT ![m] = TRUE]
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ ctr' = [ctr EXCEPT ![m] = {}]
    /\ pend' = [pend EXCEPT ![m] = {}]
    /\ UNCHANGED <<cvars, lvars, chvars, part, fenced, view, evars, gvars>>

\* Fault: a response computed now arrives later (and may arrive again).
DelayView(m) ==
    /\ Contactable(m)
    /\ mst[m] # "removed"
    /\ ~lateView.full
    /\ Can("delay", MaxDelays)
    /\ lateView' = [m |-> m, v |-> NewView(m), newer |-> TRUE, full |-> TRUE]
    /\ Spend("delay")
    /\ UNCHANGED <<cvars, lvars, late, rep, mvars, tag, gvars>>

\* The cursor rule: a response not newer than the cursor is ignored.
DeliverLateView ==
    /\ lateView.full
    /\ up[lateView.m] /\ ~gone[lateView.m]
    /\ lateView.newer \/ Mutant = "no_cursor_check"
    /\ view' = [view EXCEPT ![lateView.m] = lateView.v]
    /\ lateView' = [lateView EXCEPT !.newer = FALSE]
    /\ UNCHANGED <<cvars, lvars, late, rep, up, part, gone, fenced, ctr, pend, evars, gvars>>

-----------------------------------------------------------------------------
(* Machine reconciler (Machine reconciler order, Start failure, Boot       *)
(* fencing, Status reports; G07, G08, G22, A06, A14, A15, A18).            *)

ListedActive(m, i, g) == [i |-> i, g |-> g, st |-> "active"] \in view[m].rows
ListedStopping(m, i, g) == [i |-> i, g |-> g, st |-> "stopping"] \in view[m].rows


\* Removal half of a reconcile pass (atomic): remove every container to
\* remove, then report each stopping allocation with no container left as
\* removed (resent until a voter acknowledges it committed).
ReconcileRemove(m) ==
    /\ up[m] /\ ~gone[m]
    /\ LET left == ctr[m] \ ToRemove(m)
           reps == RemovedReports(m, view[m], left) IN
        /\ ToRemove(m) # {} \/ ~(reps \subseteq rep)
        /\ ctr' = [ctr EXCEPT ![m] = left]
        /\ rep' = rep \cup reps
    /\ UNCHANGED <<cvars, lvars, late, lateView, up, part, gone, fenced, view, pend, evars, gvars>>

\* The 60 s resync resends the status of every running container (only
\* resends that would change something are modelled: apply ignores repeats).
Resync(m) ==
    /\ up[m] /\ ~gone[m]
    /\ LET rs == {[i |-> c.i, g |-> c.g, m |-> m, s |-> "running", old |-> FALSE] :
                    c \in {x \in ctr[m] : x.on /\ \E r \in alloc :
                             r.i = x.i /\ r.g = x.g /\ r.m = m /\ r.st = "active" /\ r.rs # "running"}} IN
        /\ ~(rs \subseteq rep)
        /\ rep' = rep \cup rs
    /\ UNCHANGED <<cvars, lvars, late, lateView, mvars, evars, gvars>>

NewDigest(i, g) == IF Mutant = "pull_by_tag" THEN tag[Pod[i]] ELSE gdig[Pod[i]][g]

\* Start attempts for the pairs in S: adopt the container with those labels
\* if one exists, else create it from the generation's digest; the pairs in
\* `fail` fail to pull or start.
AttemptAll(m, S, fail) ==
    LET adopt == IF Mutant = "adopt_running_only" THEN {}
                 ELSE {c \in ctr[m] : <<c.i, c.g>> \in S}
        fresh == {p \in S : ~\E c \in adopt : <<c.i, c.g>> = p} IN
    ctr' = [ctr EXCEPT ![m] =
              (@ \ adopt)
              \cup {[c EXCEPT !.on = (<<c.i, c.g>> \notin fail)] : c \in adopt}
              \cup {[i |-> p[1], g |-> p[2], d |-> NewDigest(p[1], p[2]), on |-> p \notin fail] : p \in fresh}]

\* What a start pass may start: listed active (the view is read at the
\* attempt: the listed generation only), not in backoff, not running, boot
\* fence and depends_on satisfied.
Startable(m) ==
    {p \in Pairs :
        /\ ListedActive(m, p[1], p[2])
        /\ p \notin pend[m]
        /\ ~\E c \in ctr[m] : c.i = p[1] /\ c.g = p[2] /\ c.on
        /\ Stateful[p[1]] => (~fenced[m] \/ Mutant = "no_boot_fence")
        /\ Mutant = "ignore_depends_on" \/ Deps[p[1]] \subseteq view[m].ready}

\* Start half of a reconcile pass (atomic), only once nothing is left to remove.
ReconcileStart(m) ==
    /\ up[m] /\ ~gone[m]
    /\ Mutant = "start_before_remove" \/ ToRemove(m) = {}
    /\ Startable(m) # {}
    /\ \E fail \in SUBSET Startable(m) :
        /\ used["sf"] + Cardinality(fail) <= MaxStartFailures
        /\ AttemptAll(m, Startable(m), fail)
        /\ rep' = rep \cup {[i |-> p[1], g |-> p[2], m |-> m,
                             s |-> IF p \in fail THEN "failed" ELSE "running", old |-> FALSE] : p \in Startable(m)}
        /\ pend' = [pend EXCEPT ![m] = @ \cup fail]
        /\ used' = [used EXCEPT !["sf"] = @ + Cardinality(fail)]
    /\ UNCHANGED <<cvars, lvars, late, lateView, up, part, gone, fenced, view, tag, gvars>>

\* Start failure rule: the backoff timer fires and the start is retried (by
\* the next ReconcileStart, which reads the view again).
RetryStart(m, i, g) ==
    /\ Mutant # "no_start_retry"
    /\ up[m] /\ ~gone[m]
    /\ <<i, g>> \in pend[m]
    /\ pend' = [pend EXCEPT ![m] = @ \ {<<i, g>>}]
    /\ IF Mutant = "retry_without_reread" /\ ~\E c \in ctr[m] : c.i = i /\ c.g = g /\ c.on
         THEN /\ AttemptAll(m, {<<i, g>>}, {})
              /\ rep' = rep \cup {[i |-> i, g |-> g, m |-> m, s |-> "running", old |-> FALSE]}
         ELSE UNCHANGED <<ctr, rep>>
    /\ UNCHANGED <<cvars, lvars, late, lateView, up, part, gone, fenced, view, evars, gvars>>

-----------------------------------------------------------------------------
(* Machine faults.                                                         *)

\* A daemon crash leaves its containers running; a host crash stops them
\* (restart policy `no`). Boot fencing (plan, after the review): after ANY
\* start of the daemon, a host boot or a daemon restart, it starts a stateful
\* instance only after a voter has confirmed its allocation. The reverted rule
\* (host boot only) is mutants/prefix_fence_on_host_boot_only.cfg.
Crash(m, host) ==
    /\ up[m]
    /\ Can("crash", MaxCrashes)
    /\ up' = [up EXCEPT ![m] = FALSE]
    /\ pend' = [pend EXCEPT ![m] = {}]
    /\ fenced' = [fenced EXCEPT ![m] = (host \/ Mutant # "prefix_fence_on_host_boot_only")]
    /\ ctr' = IF host THEN [ctr EXCEPT ![m] = {[c EXCEPT !.on = FALSE] : c \in @}] ELSE ctr
    /\ Spend("crash")
    /\ UNCHANGED <<cvars, lvars, chvars, part, gone, view, tag, gvars>>

Restart(m) ==
    /\ ~up[m]
    /\ ~gone[m]
    /\ up' = [up EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<cvars, lvars, chvars, part, gone, fenced, view, ctr, pend, evars, gvars>>

Partition(m) ==
    /\ ~part[m]
    /\ Can("part", MaxPartitions)
    /\ part' = [part EXCEPT ![m] = TRUE]
    /\ Spend("part")
    /\ UNCHANGED <<cvars, lvars, chvars, up, gone, fenced, view, ctr, pend, tag, gvars>>

Heal(m) ==
    /\ part[m]
    /\ part' = [part EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<cvars, lvars, chvars, up, gone, fenced, view, ctr, pend, evars, gvars>>

\* Nothing is in flight and no fault is active: the run may stop here
\* (explicit terminal stuttering, so deadlock checking stays on).
Done ==
    /\ \A m \in Machines : (up[m] \/ gone[m]) /\ ~part[m]
    /\ quorum /\ ~stale /\ late = {} /\ rep = {}
    /\ UNCHANGED vars

-----------------------------------------------------------------------------

Next ==
    \/ \E i \in Inst, m \in Machines : Schedule(i, m) \/ ScheduleDelayed(i, m)
    \/ \E i \in Inst : Shortage(i) \/ StaleShortage(i)
    \/ \E i \in Inst, m \in Machines : StalePropose(i, m, gen[Pod[i]])
    \/ DeliverLate
    \/ \E r \in alloc : ReleaseInstance(r) \/ Reallocate(r)
    \/ \E p \in rep : ApplyReport(p)
    \/ \E m \in Machines : CommitUnreachable(m) \/ FalseSuspect(m) \/ HearFrom(m)
    \/ LeaderChange \/ NoticeDeposed \/ LoseQuorum \/ RegainQuorum
    \/ \E i \in Inst : ScaleDown(i) \/ ScaleUp(i)
    \/ \E p \in Pods : Update(p) \/ PushTag(p)
    \/ \E m \in Machines, s \in {"cordoned", "draining"} : SetMachineState(m, s)
    \/ \E m \in Machines : RemoveMachine(m)
    \/ \E m \in Machines : ServeView(m) \/ AnswerGone(m) \/ DelayView(m)
    \/ DeliverLateView
    \/ \E m \in Machines : ReconcileRemove(m) \/ ReconcileStart(m) \/ Resync(m)
    \/ \E m \in Machines, i \in Inst, g \in Gens : RetryStart(m, i, g)
    \/ \E m \in Machines, host \in BOOLEAN : Crash(m, host)
    \/ \E m \in Machines : Restart(m) \/ Partition(m) \/ Heal(m)
    \/ Done

Spec == Init /\ [][Next]_vars

\* Fairness for the liveness baselines, one mechanism per conjunct (plan,
\* "Frozen check set", rows A07, A11, A15):
\*  - Schedule: the scheduler loop on the leader;
\*  - DeliverLate, ApplyReport: OpenRaft committing while a quorum exists
\*    (ApplyReport also stands for the report resend until acknowledged);
\*  - NoticeDeposed: the deposed leader's heartbeat timeout;
\*  - ServeView, AnswerGone: the member's view long-poll (reconnect timer);
\*  - ReconcileRemove, ReconcileStart: the machine reconcile pass (reconcile
\*    timer, and the adoption pass at daemon start);
\*  - RetryStart: the start backoff timer;
\*  - Resync: the 60 s status resync;
\*  - CommitUnreachable: the 60 s unreachable timer and its commit;
\*  - ReleaseInstance, Reallocate: the cluster reconciler loop.
\* No fairness on faults (LeaderChange, Crash, Partition, FalseSuspect,
\* LoseQuorum, the delayed and stale proposals, DelayView), on healing or
\* restart (RegainQuorum, Heal, Restart, HearFrom), or on clients and the
\* operator (Scale, Update, PushTag, SetMachineState, RemoveMachine).
Fairness ==
    /\ \A i \in Inst : WF_vars(\E m \in Machines : Schedule(i, m))
    /\ WF_vars(DeliverLate)
    /\ WF_vars(\E p \in rep : ApplyReport(p))
    /\ WF_vars(NoticeDeposed)
    /\ \A m \in Machines :
        /\ WF_vars(ServeView(m))
        /\ WF_vars(AnswerGone(m))
        /\ WF_vars(ReconcileRemove(m))
        /\ WF_vars(ReconcileStart(m))
        /\ WF_vars(\E i \in Inst, g \in Gens : RetryStart(m, i, g))
        /\ WF_vars(Resync(m))
        /\ WF_vars(CommitUnreachable(m))
    /\ WF_vars(\E r \in alloc : ReleaseInstance(r))
    /\ WF_vars(\E r \in alloc : Reallocate(r))

LiveSpec == Spec /\ Fairness

-----------------------------------------------------------------------------
(* Properties, named as in the scenario register.                          *)

SameKey(a, b) == a.i = b.i /\ a.g = b.g /\ a.m = b.m

\* A02, G05: reservations never exceed allocatable capacity.
G05_NoOverCapacity == \A m \in Machines : Load(m) <= Cap[m]

\* A03: a new allocation lands only on a machine eligible when it commits.
NoAllocationOnIneligibleMachine ==
    [][\A r \in alloc' : (~\E r0 \in alloc : SameKey(r0, r)) => Eligible(r.m)]_vars

\* A04, G06: isolation policies hold on every machine.
G06_IsolationHeld ==
    \A r1, r2 \in alloc : r1.m = r2.m => Compatible(r1.i, r2.i)

\* A05, A07, G04: one owner per instance and generation, and one per
\* stateful instance.
G04_SingleOwner ==
    \A r1, r2 \in alloc : (r1 # r2 /\ r1.i = r2.i) => (r1.g # r2.g /\ ~Stateful[r1.i])

\* A06, G08: at most one container per allocation and generation on a machine.
G08_NoDuplicateContainer ==
    \A m \in Machines : \A c1, c2 \in ctr[m] : (c1.i = c2.i /\ c1.g = c2.g) => c1 = c2

\* A08, G07: a stateful instance runs on at most one machine.
G07_NoConcurrentStatefulWriter ==
    \A m1, m2 \in Machines : \A c1 \in ctr[m1], c2 \in ctr[m2] :
        (Stateful[c1.i] /\ c1.i = c2.i /\ c1.on /\ c2.on) => m1 = m2

\* A09: a machine never starts an allocation whose release its view has seen.
ViewNeverRunsReleasedAllocation ==
    [][\A m \in Machines : \A c \in ctr'[m] :
         (c.on /\ c \notin ctr[m]) => <<c.i, c.g>> \notin relSeen[m]]_vars

\* A10: a live daemon stops a running container only when the committed
\* state no longer gives it that allocation, or its view has seen the release.
NoStopWithoutCommit ==
    [][\A m \in Machines : (up[m] /\ up'[m]) =>
         \A c \in ctr[m] : (c.on /\ c \notin ctr'[m]) =>
             (~ActiveRow(c.i, c.g, m) \/ <<c.i, c.g>> \in relSeen[m])]_vars

\* A12: one capacity.required event per shortage.
OneCapacityEventPerShortage == \A i \in Inst : capEv[i] <= 1

\* A13, G22: every container runs the digest fixed for its generation.
G22_OneDigestPerGeneration ==
    \A m \in Machines : \A c \in ctr[m] : c.d = gdig[Pod[c.i]][c.g]

\* A13: at most one instance of a pod holds two generations at once.
AtMostOneSurge ==
    \A p \in Pods : Cardinality({i \in InstOf(p) : Cardinality(RowsOf(i)) > 1}) <= 1

\* A13: one running copy of a stateful ordinal, across machines and generations.
OneCopyPerStatefulOrdinal ==
    \A m1, m2 \in Machines : \A c1 \in ctr[m1], c2 \in ctr[m2] :
        (Stateful[c1.i] /\ c1.i = c2.i /\ c1.on /\ c2.on) => (m1 = m2 /\ c1 = c2)

\* A14: a dependent container starts only after its dependency was Ready.
DependsOnOrder ==
    [][\A m \in Machines : \A c \in ctr'[m] :
         (c.on /\ c \notin ctr[m]) => Deps[c.i] \subseteq everReady]_vars

\* A15: no reservation is held on a removed machine, and an active one is
\* held only for a desired instance.
NoLeakedReservation ==
    \A r \in alloc : mst[r.m] # "removed" /\ (r.st = "active" => desired[r.i])

\* A16: a committed status belongs to the allocation whose machine reported it.
StatusOnlyForCurrentAllocation ==
    \A r \in alloc : (r.rs # "none" /\ r.st = "active") =>
        \E c \in ctr[r.m] : c.i = r.i /\ c.g = r.g

\* A17: a row is deleted without its container gone only on a machine that
\* is committed unreachable, or by a forced removal.
ReallocateOnlyWhenCommittedUnreachable ==
    [][\A r \in alloc : (~\E r1 \in alloc' : SameKey(r1, r)) =>
         \/ ~reach[r.m]
         \/ mst'[r.m] = "removed"
         \/ (r.st = "stopping" /\ ~\E c \in ctr[r.m] : c.i = r.i /\ c.g = r.g)]_vars

\* A18: running containers never exceed a machine's slots.
NoPhysicalOverCommit ==
    \A m \in Machines : Cardinality({c \in ctr[m] : c.on}) <= Cap[m]

-----------------------------------------------------------------------------
(* Liveness (frozen table): (Trigger /\ Healthy) ~> (Goal \/ ~Healthy).    *)

\* No fault active anywhere that the rows name: every machine is up (or has
\* been told it is gone) and reaches the voters, and a quorum exists.
Healthy ==
    /\ quorum
    /\ \A m \in Machines : (up[m] \/ gone[m]) /\ ~part[m]

HealthyAt(m) == up[m] /\ ~gone[m] /\ ~part[m]

StaleOn(m, i, g) == (\E c \in ctr[m] : c.i = i /\ c.g = g) /\ ~ActiveRow(i, g, m)

\* A07: a copy the committed state no longer gives the machine is removed
\* once the machine is up and reaches a voter.
StaleCopyEventuallyRemoved ==
    \A m \in Machines, i \in Inst, g \in Gens :
        (StaleOn(m, i, g) /\ HealthyAt(m)) ~> (~StaleOn(m, i, g) \/ ~HealthyAt(m))

RunsCurrent(i) ==
    \E m \in Machines : \E c \in ctr[m] :
        c.i = i /\ c.g = gen[Pod[i]] /\ c.on /\ ActiveRow(i, gen[Pod[i]], m)

NoEligible == ~\E m \in Machines : Eligible(m)

\* A11: a desired instance reaches Running while it stays desired and some
\* machine is eligible.
PendingEventuallyRuns ==
    \A i \in Inst :
        (desired[i] /\ ~RunsCurrent(i) /\ Healthy) ~>
            (RunsCurrent(i) \/ ~desired[i] \/ NoEligible \/ ~Healthy)

\* A15 (a): a failed start is retried while the allocation is current.
FailedStartRetried ==
    \A m \in Machines, i \in Inst, g \in Gens :
        (<<i, g>> \in pend[m] /\ ActiveRow(i, g, m) /\ Healthy) ~>
            ((\E c \in ctr[m] : c.i = i /\ c.g = g /\ c.on) \/ ~ActiveRow(i, g, m) \/ ~Healthy)

\* A15 (b): a stateless allocation on a machine that died before Running is
\* reallocated after the unreachable delay.
DeadMachineReallocated ==
    \A m \in Machines, i \in Inst, g \in Gens :
        (~Stateful[i] /\ ~up[m] /\ ActiveRow(i, g, m) /\ quorum) ~>
            (~ActiveRow(i, g, m) \/ up[m] \/ ~quorum)

FailedStartEventuallyRetried == FailedStartRetried /\ DeadMachineReallocated

-----------------------------------------------------------------------------
(* Witness goal (A01).                                                     *)

AllInstancesRunning == \A i \in Inst : desired[i] => RunsCurrent(i)
NotAllInstancesRunning == ~AllInstancesRunning

=============================================================================
