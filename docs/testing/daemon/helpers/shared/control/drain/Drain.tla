-------------------------------- MODULE Drain ------------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS n1, n2, n3, c1, c2, Nodes, Clients, FaultBudget, Mutant
VARIABLE s
vars == <<s>>
Faults == {"crash","leaderChange","force","reboot"}
Target(c) == IF c = c1 THEN n1 ELSE n2
Phases == {"active","draining","drained","removed"}
Alloc == [node:Nodes, phase:{"ready","stopping"}]
Available(f) == s.faults[f] < FaultBudget

Init ==
    s = [requested |-> {}, phase |-> [n \in Nodes |-> "active"], up |-> Nodes,
         alloc |-> [c \in Clients |-> {[node |-> Target(c), phase |-> "ready"]}],
         pending |-> {}, observed |-> {}, leader |-> n3, events |-> {},
         rebooted |-> {}, gone |-> {}, fenced |-> {},
         faults |-> [f \in Faults |-> 0]]

TypeOK ==
    /\ s.requested \subseteq Clients /\ s.phase \in [Nodes -> Phases] /\ s.up \subseteq Nodes
    /\ s.alloc \in [Clients -> SUBSET Alloc] /\ s.pending \subseteq Clients /\ s.observed \subseteq Clients
    /\ s.leader \in Nodes /\ s.events \subseteq Nodes /\ s.gone \subseteq Nodes
    /\ s.rebooted \subseteq Nodes /\ s.fenced \subseteq Nodes
    /\ s.faults \in [Faults -> 0..FaultBudget]

Holds(n) == \E c \in Clients : \E a \in s.alloc[c] : a.node = n
Drained(c) == s.phase[Target(c)] \in {"drained","removed"} /\ ~Holds(Target(c))
ApplyDrain(c) ==
    /\ c \notin s.requested /\ s.phase[Target(c)] = "active"
    /\ s' = [s EXCEPT !.requested = @ \cup {c}, !.phase[Target(c)] = "draining"]
StopContainer(c) ==
    /\ \E a \in s.alloc[c] :
         /\ s.phase[a.node] \in {"draining","drained"} /\ a.node \in s.up /\ a.phase = "ready"
         /\ s' = [s EXCEPT !.alloc[c] = (@ \ {a}) \cup {[a EXCEPT !.phase = "stopping"]}]
ReleaseAllocation(c) ==
    /\ \E a \in s.alloc[c] :
         /\ a.node \in s.up /\ a.phase = "stopping"
         /\ s' = [s EXCEPT !.alloc[c] = @ \ {a}, !.pending = @ \cup {c}]
PlaceAllocation(c,n) ==
    /\ c \in s.pending /\ n \in s.up /\ s.phase[n] # "removed"
    /\ s.phase[n] = "active" \/ Mutant = "allocate_on_draining_machine"
    /\ s' = [s EXCEPT !.alloc[c] = {[node |-> n,phase |-> "ready"]},
                !.pending = @ \ {c}, !.observed = @ \cup {c}]
ReconcileDrain(n) ==
    /\ s.phase[n] = "draining" /\ ~Holds(n)
    /\ s' = [s EXCEPT !.phase[n] = "drained", !.events = @ \cup {n}]
Crash(n) ==
    /\ n \in s.up /\ Available("crash")
    /\ s' = [s EXCEPT !.up = @ \ {n}, !.faults["crash"] = @ + 1,
                !.phase[n] = IF Mutant = "drain_state_in_memory" /\ @ = "draining" THEN "active" ELSE @]
Restart(n) ==
    /\ n \notin s.up /\ s.phase[n] # "removed"
    /\ s' = [s EXCEPT !.up = @ \cup {n}]
ChangeLeader(n) ==
    /\ n \in s.up \ {s.leader} /\ Available("leaderChange")
    /\ s' = [s EXCEPT !.leader = n, !.faults["leaderChange"] = @ + 1]
ForceRemove(n) ==
    /\ n \notin s.up /\ s.phase[n] # "removed" /\ Available("force")
    /\ s' = [s EXCEPT !.phase[n] = "removed",
                !.alloc = [c \in Clients |-> {a \in s.alloc[c] : a.node # n}],
                !.pending = @ \cup {c \in Clients : \E a \in s.alloc[c] : a.node = n},
                !.faults["force"] = @ + 1]
RebootRemoved(n) ==
    /\ s.phase[n] = "removed" /\ n \notin s.up /\ Available("reboot")
    /\ s' = [s EXCEPT !.up = @ \cup {n}, !.rebooted = @ \cup {n}, !.faults["reboot"] = @ + 1]
ConfirmView(n) ==
    /\ n \in s.rebooted \cap s.up /\ n \notin s.gone
    /\ s.phase[n] = "removed" /\ Mutant # "gone_as_unavailable"
    /\ s' = [s EXCEPT !.gone = @ \cup {n}]
StopFencedDaemon(n) ==
    /\ n \in s.gone \cap s.up
    /\ s' = [s EXCEPT !.up = @ \ {n}, !.fenced = @ \cup {n}]

Next ==
    \/ \E c \in Clients :
         ApplyDrain(c) \/ StopContainer(c) \/ ReleaseAllocation(c)
         \/ \E n \in Nodes : PlaceAllocation(c,n)
    \/ \E n \in Nodes :
         ReconcileDrain(n) \/ Crash(n) \/ Restart(n) \/ ChangeLeader(n) \/ ForceRemove(n)
         \/ RebootRemoved(n) \/ ConfirmView(n) \/ StopFencedDaemon(n)
    \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars
Schedule(c) == \E n \in Nodes : PlaceAllocation(c,n)
MachineReconcile(c) == StopContainer(c) \/ ReleaseAllocation(c)
DrainFairness ==
    /\ \A c \in Clients : WF_vars(Schedule(c)) /\ WF_vars(MachineReconcile(c))
    /\ \A n \in Nodes : WF_vars(ReconcileDrain(n))
ConcurrentSpec == Spec /\ DrainFairness
RecoverSpec == ConcurrentSpec /\ \A n \in Nodes :
    WF_vars(Restart(n)) /\ WF_vars(ConfirmView(n)) /\ WF_vars(StopFencedDaemon(n))

PermanentlyNoRoom == \A n \in Nodes : s.phase[n] # "active"
Completes(c) == Drained(c) /\ (Target(c) \in s.events \/ s.phase[Target(c)] = "removed")
                /\ (PermanentlyNoRoom \/ \E a \in s.alloc[c] : a.phase = "ready" /\ s.phase[a.node] = "active")
CON003_ConcurrentDrainsFinish ==
    (s.requested = Clients /\ s.up = Nodes)
       ~> ((\A c \in Clients : Completes(c)) \/ s.up # Nodes)
REC009_DrainEventuallyCompletes ==
    \A c \in Clients : (c \in s.requested /\ Target(c) \in s.up) ~> Completes(c)
REC008_RemovedStaysRemoved ==
    \A n \in Nodes : (n \in s.rebooted) ~> (n \in s.fenced /\ s.phase[n] = "removed" /\ ~Holds(n))
=============================================================================
