------------------------------- MODULE Gossip ------------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS n1, n2, n3, c1, c2, Nodes, Clients, FaultBudget, Mutant
VARIABLE s
vars == <<s>>
Subject(c) == IF c = c1 THEN n2 ELSE n3
Faults == {"falseSuspicion","flap","partition","leaderChange","forgery","replay","loss"}
Cases == {"alive","suspect","dead"}
Available(f) == s.faults[f] < FaultBudget

Init ==
    s = [leader |-> n1, reachable |-> Nodes, partitioned |-> {}, delay |-> [n \in Nodes |-> 0],
         lastContact |-> Nodes, hint |-> [n \in Nodes |-> "alive"],
         incarnation |-> [n \in Nodes |-> 0], packet |-> {}, ack |-> {},
         faults |-> [f \in Faults |-> 0]]
Packet == [node:Nodes, inc:0..1, hint:Cases, authentic:BOOLEAN]
TypeOK ==
    /\ s.leader \in Nodes /\ s.reachable \subseteq Nodes /\ s.partitioned \subseteq Nodes
    /\ s.delay \in [Nodes -> 0..2] /\ s.lastContact \subseteq Nodes
    /\ s.hint \in [Nodes -> Cases] /\ s.incarnation \in [Nodes -> 0..1]
    /\ s.packet \subseteq Packet /\ s.ack \subseteq Packet
    /\ s.faults \in [Faults -> 0..FaultBudget]

FalseSuspicion(n) ==
    /\ n \notin s.partitioned /\ s.hint[n] = "alive" /\ Available("falseSuspicion")
    /\ s' = [s EXCEPT !.hint[n] = "dead", !.faults["falseSuspicion"] = @ + 1,
                !.reachable = IF Mutant = "commit_on_dead_hint" THEN @ \ {n} ELSE @]
Flap(n) ==
    /\ s.hint[n] # "alive" /\ Available("flap")
    /\ s' = [s EXCEPT !.hint[n] = "alive", !.incarnation[n] = 1, !.faults["flap"] = @ + 1]
Partition(n) ==
    /\ Available("partition")
    /\ s' = [s EXCEPT !.partitioned = {n}, !.lastContact = @ \ {n}, !.faults["partition"] = @ + 1]
Heal ==
    /\ s.partitioned # {} /\ s' = [s EXCEPT !.partitioned = {}]
ChangeLeader(n) ==
    /\ n # s.leader /\ Available("leaderChange")
    /\ s' = [s EXCEPT !.leader = n, !.delay = [k \in Nodes |-> 0], !.faults["leaderChange"] = @ + 1]
Contact(n) ==
    /\ n \notin s.partitioned
    /\ s' = [s EXCEPT !.lastContact = @ \cup {n}, !.delay[n] = 0,
                !.reachable = IF Mutant = "reachable_only_on_timer" THEN @ ELSE @ \cup {n}]
Timer(n) ==
    /\ n \in s.partitioned /\ s.delay[n] < 2
    /\ s' = [s EXCEPT !.delay[n] = @ + 1]
SetUnreachable(n) ==
    /\ n \in s.partitioned /\ s.delay[n] = 2
    /\ s' = [s EXCEPT !.reachable = @ \ {n}]
SendAuthentic(n) ==
    /\ s.packet = {}
    /\ s' = [s EXCEPT !.packet = {[node |-> n, inc |-> s.incarnation[n], hint |-> s.hint[n],
                                  authentic |-> TRUE]}]
InjectForgery(n) ==
    /\ Available("forgery") /\ s.packet = {}
    /\ s' = [s EXCEPT !.packet = {[node |-> n, inc |-> s.incarnation[n], hint |-> "dead", authentic |-> FALSE]},
                !.faults["forgery"] = @ + 1]
ReplayStale(n) ==
    /\ Available("replay") /\ s.packet = {} /\ s.incarnation[n] = 1
    /\ s' = [s EXCEPT !.packet = {[node |-> n, inc |-> 0, hint |-> "dead", authentic |-> TRUE]},
                !.faults["replay"] = @ + 1]
LosePacket ==
    /\ s.packet # {} /\ Available("loss")
    /\ s' = [s EXCEPT !.packet = {}, !.faults["loss"] = @ + 1]
ReceiveGossip(p) ==
    LET current == p.inc = s.incarnation[p.node] /\ p.hint = s.hint[p.node]
        accept == (p.authentic /\ current) \/ (Mutant = "accept_untagged" /\ ~p.authentic)
    IN s' = [s EXCEPT !.packet = {}, !.ack = IF accept THEN @ \cup {p} ELSE @,
                       !.hint[p.node] = IF accept THEN p.hint ELSE @]

Next ==
    \/ \E c \in Clients :
         LET n == Subject(c) IN
             FalseSuspicion(n) \/ Flap(n) \/ Partition(n) \/ Contact(n)
             \/ Timer(n) \/ SetUnreachable(n) \/ SendAuthentic(n) \/ InjectForgery(n) \/ ReplayStale(n)
    \/ \E n \in Nodes : ChangeLeader(n)
    \/ \E p \in s.packet : ReceiveGossip(p)
    \/ Heal \/ LosePacket \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars
LiveSpec == Spec /\ \A c \in Clients : WF_vars(Contact(Subject(c)))

COO002_HintsNeverCommit ==
    [][\A n \in s.reachable \ s.reachable' :
            n \in s.partitioned /\ s.delay[n] = 2 /\ s.leader' = s.leader]_vars
SEC006_GossipForgeryInert ==
    [][\A p \in s.packet : ( ~p.authentic \/ p.inc < s.incarnation[p.node])
                           /\ ReceiveGossip(p)
          => (s.hint' = s.hint /\ s.incarnation' = s.incarnation
              /\ s.ack' = s.ack /\ s.reachable' = s.reachable)]_vars
REC004_ReachableAgainOnContact ==
    \A c \in Clients : (Subject(c) \notin s.reachable /\ Subject(c) \notin s.partitioned)
                        ~> (Subject(c) \in s.reachable \/ Subject(c) \in s.partitioned)
=============================================================================
