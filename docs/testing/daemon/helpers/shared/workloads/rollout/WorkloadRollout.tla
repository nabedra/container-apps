--------------------------- MODULE WorkloadRollout ----------------------------
EXTENDS Naturals, FiniteSets

CONSTANTS Mode, Mutant, Machines, Clients, LeaderBudget, StartFailureBudget,
          DelayBudget, TagBudget, RemovalDelayBudget

Ordinals == 1..2
Gens == 1..3
Digests == 1..3
Rows == [i : Ordinals, g : Gens, machine : Machines, stopping : BOOLEAN]
VARIABLES db, local, wire, used, bad
vars == <<db, local, wire, used, bad>>
Keys == {"leader","failure","delay","tag","removal"}
Spend(k) == used' = [used EXCEPT ![k] = @ + 1]
On(i) == {r \in db.rows : r.i = i}
Placed(i,g) == \E r \in On(i) : r.g = g
Stale(i) == {r \in On(i) : r.g # db.g}
Copies(i) == Cardinality(On(i))
Surging == {i \in Ordinals : Copies(i) > 1}
IsStateful == Mode \in {"stateful","complete-stateful"}
HardLimit == IF IsStateful THEN 1 ELSE 2
Target(i,g) == IF IsStateful \/ g # 2 THEN i ELSE 3
Ready(r) == <<r.i,r.g,r.machine>> \in local.started
Done == \A i \in 1..db.want : \E r \in On(i) : r.g = db.g /\ Ready(r) /\ Copies(i)=1
Idle == [i |-> 0, g |-> 0, machine |-> 0]
Attempts == [i : Ordinals, g : Gens, machine : Machines]
Ref(r) == [i |-> r.i, g |-> r.g, machine |-> r.machine]
Stop(r) == [r EXCEPT !.stopping = TRUE]
Kept(i,r) == IF i > db.want THEN Stop(r) ELSE r

Init ==
  /\ db = [g |-> 1, pin |-> [g \in Gens |-> 1], want |-> 2,
           rows |-> {}, client |-> {}, term |-> 0]
  /\ local = [started |-> {}, attempt |-> Idle, view |-> 1, tag |-> 1, forgotten |-> FALSE]
  /\ wire = [held |-> Idle, removed |-> {}, delayedRemoval |-> {}]
  /\ used = [k \in Keys |-> 0]
  /\ bad = {}
TypeOK ==
  /\ db \in [g : Gens, pin : [Gens -> Digests], want : 1..2,
              rows : SUBSET Rows, client : SUBSET Clients, term : 0..LeaderBudget]
  /\ local \in [started : SUBSET (Ordinals \X Gens \X Machines), attempt : Attempts \cup {Idle},
                 view : Gens, tag : Digests, forgotten : BOOLEAN]
  /\ wire \in [held : Attempts \cup {Idle}, removed : SUBSET Rows, delayedRemoval : SUBSET Rows]
  /\ used \in [Keys -> Nat]
  /\ bad \subseteq {"generation","digest","surge","stateful"}

CommitUpdate(c) ==
  /\ c \notin db.client /\ db.g < IF Mode = "generation" THEN 3 ELSE 2
  /\ db' = [db EXCEPT !.g = @ + 1, !.pin[db.g+1] = local.tag, !.client = @ \cup {c}]
  /\ UNCHANGED <<local,wire,used,bad>>
CommitScale(n) ==
  /\ n # db.want
  /\ Mode \in {"surge","stateful"}
  /\ db' = [db EXCEPT !.want = n, !.rows = {IF r.i > n THEN Stop(r) ELSE r : r \in @}]
  /\ UNCHANGED <<local,wire,used,bad>>
PushTag ==
  /\ used["tag"] < TagBudget /\ local.tag < 3
  /\ local' = [local EXCEPT !.tag = @ + 1]
  /\ Spend("tag")
  /\ UNCHANGED <<db,wire,bad>>
ElectLeader ==
  /\ db.g > 1 /\ db.term < LeaderBudget
  /\ db' = [db EXCEPT !.term = @ + 1]
  /\ local' = [local EXCEPT !.forgotten = Mutant = "forget_rollout_on_new_term"]
  /\ Spend("leader")
  /\ UNCHANGED <<wire,bad>>
StagePlacement(i,m) ==
  /\ wire.held = Idle /\ used["delay"] < DelayBudget
  /\ i <= db.want /\ ~Placed(i,db.g) /\ m=Target(i,db.g)
  /\ wire' = [wire EXCEPT !.held = [i |-> i, g |-> db.g, machine |-> m]]
  /\ Spend("delay")
  /\ UNCHANGED <<db,local,bad>>
CanPlace(i,g,m) ==
  /\ i <= db.want /\ g = db.g /\ ~Placed(i,g) /\ m=Target(i,g)
  /\ Cardinality({r \in db.rows : r.machine = m}) < 2
  /\ ~local.forgotten
  /\ IF HardLimit = 1
     THEN Copies(i) = 0 \/ Mutant = "surge_stateful"
     ELSE Copies(i) = 0 \/
       (Copies(i) = 1 /\ (Surging = {} \/ Mutant = "surge_all"))
ApplyAllocate(i,g,m) ==
  /\ CanPlace(i,g,m)
  /\ db' = [db EXCEPT !.rows = @ \cup {[i |-> i, g |-> g, machine |-> m, stopping |-> FALSE]}]
  /\ bad' = bad \cup {k \in {"surge","stateful"} :
       (k="surge" /\ Copies(i)=1 /\ Surging # {}) \/
       (k="stateful" /\ HardLimit=1 /\ Copies(i)>0)}
  /\ UNCHANGED <<local,used>>
PlaceFresh(i,m) ==
  /\ ApplyAllocate(i,db.g,m)
  /\ UNCHANGED wire
DeliverPlacement ==
  /\ wire.held # Idle
  /\ (ApplyAllocate(wire.held.i,wire.held.g,wire.held.machine)
      \/ (~CanPlace(wire.held.i,wire.held.g,wire.held.machine) /\ UNCHANGED <<db,local,used,bad>>))
  /\ wire' = [wire EXCEPT !.held = Idle]
ApplyView ==
  /\ local.view # db.g
  /\ local' = [local EXCEPT !.view = db.g]
  /\ UNCHANGED <<db,wire,used,bad>>
StartFailure(r) ==
  /\ used["failure"] < StartFailureBudget /\ local.attempt = Idle
  /\ ~r.stopping /\ r.g = local.view /\ ~Ready(r)
  /\ local' = [local EXCEPT !.attempt = Ref(r)]
  /\ Spend("failure")
  /\ UNCHANGED <<db,wire,bad>>
Start(r) ==
  LET retry == local.attempt = Ref(r)
  IN
  /\ ~r.stopping /\ ~Ready(r)
  /\ r.g = local.view \/ (retry /\ Mutant = "retry_without_reread")
  /\ local' = [local EXCEPT !.started = @ \cup {<<r.i,r.g,r.machine>>},
                            !.attempt = IF retry THEN Idle ELSE @]
  /\ bad' = bad \cup {k \in {"generation","digest"} :
              (k = "generation" /\ r.g # local.view) \/
              (k = "digest" /\ (IF Mutant = "pull_by_tag" THEN local.tag ELSE db.pin[r.g]) # db.pin[r.g])}
  /\ UNCHANGED <<db,wire,used>>
RequestStop(r) ==
  /\ r.g < db.g /\ ~r.stopping
  /\ IF IsStateful
      THEN /\ \A q \in db.rows : q.i # r.i => ~q.stopping \/ q.i > db.want
           /\ \A i \in 1..(r.i-1) : i <= db.want => \E q \in On(i) : q.g=db.g /\ Ready(q)
      ELSE (\E q \in On(r.i) : q.g > r.g /\ Ready(q)) \/ (~Ready(r) /\ r.g < local.view) \/ (Copies(r.i)>1 /\ \E q \in On(r.i) : r.g > q.g /\ r.g < db.g)
  /\ db' = [db EXCEPT !.rows = (@ \ {r}) \cup {Stop(r)}]
  /\ UNCHANGED <<local,wire,used,bad>>
DockerRemove(r) ==
  /\ r.stopping /\ r \notin wire.removed \cup wire.delayedRemoval
  /\ local' = [local EXCEPT !.started = @ \ {<<r.i,r.g,r.machine>>}]
  /\ wire' = [wire EXCEPT !.removed = @ \cup {r}]
  /\ UNCHANGED <<db,used,bad>>
DelayRemovalReport(r) ==
  /\ r \in wire.removed /\ used["removal"] < RemovalDelayBudget
  /\ wire' = [wire EXCEPT !.removed = @ \ {r}, !.delayedRemoval = @ \cup {r}]
  /\ Spend("removal")
  /\ UNCHANGED <<db,local,bad>>
ApplyRemoved(r) ==
  /\ r \in wire.removed \cup wire.delayedRemoval
  /\ db' = [db EXCEPT !.rows = @ \ {r}]
  /\ wire' = [wire EXCEPT !.removed = @ \ {r}, !.delayedRemoval = @ \ {r}]
  /\ UNCHANGED <<local,used,bad>>
Allocate == \E i \in Ordinals, m \in Machines : PlaceFresh(i,m)
StopOld == \E r \in db.rows : RequestStop(r)
Remove == \E r \in db.rows : DockerRemove(r)
Confirm == \E r \in db.rows : ApplyRemoved(r)
StartOne == \E r \in db.rows : Start(r)
Next ==
  \/ \E c \in Clients : CommitUpdate(c)
  \/ \E n \in 1..2 : CommitScale(n)
  \/ PushTag \/ ElectLeader \/ ApplyView \/ Allocate \/ DeliverPlacement
  \/ \E i \in Ordinals, m \in Machines : StagePlacement(i,m)
  \/ StartOne \/ StopOld \/ Remove \/ Confirm
  \/ \E r \in db.rows : StartFailure(r) \/ DelayRemovalReport(r)
Spec == Init /\ [][Next]_vars
LiveSpec == Spec /\ WF_vars(ApplyView) /\ WF_vars(Allocate) /\ WF_vars(StartOne)
            /\ WF_vars(StopOld) /\ WF_vars(Remove) /\ WF_vars(Confirm)
CON013_OnlyCurrentGenerationStarts == bad \cap {"generation","digest"} = {}
CON014_AtMostOneSurge == "surge" \notin bad /\ Cardinality(Surging) <= 1
CON015_OneCopyPerStatefulOrdinal == "stateful" \notin bad /\ \A i \in Ordinals : Copies(i) <= 1
REC012_RolloutEventuallyCompletes == (db.g > 1) ~> Done
=============================================================================
