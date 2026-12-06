------------------------------ MODULE Election -----------------------------
EXTENDS Naturals, FiniteSets
CONSTANTS n1, n2, n3, n4, c1, c2, Nodes, Clients, Profile, FaultBudget, Mutant
VARIABLE s
vars == <<s>>
InitialVoters == {n1,n2,n3}
Terms == 1..3
Faults == {"leaderPause","voterLeave","delay","restart"}
Msg == [from:Nodes,to:Nodes,term:Terms,kind:{"vote","append","propose"}]
Endpoint(c) == IF c = c1 THEN n1 ELSE n2
Available(f) == s.faults[f] < FaultBudget

Init ==
    s = [term |-> 1, voters |-> InitialVoters, alive |-> Nodes, removed |-> {},
         ballots |-> [n \in Nodes |-> {}],
         leaders |-> [t \in Terms |-> IF Profile = "boot" /\ t = 1 THEN {n1} ELSE {}], queue |-> {}, delayed |-> {},
         appliedTerm |-> [n \in Nodes |-> 1], contact |-> [c \in Clients |-> {}],
         responses |-> [c \in Clients |-> "none"], fenced |-> {},
         acceptedRemoved |-> {}, requests |-> {},
         faults |-> [f \in Faults |-> 0]]

TypeOK ==
    /\ s.term \in Terms /\ s.voters \subseteq Nodes /\ s.alive \subseteq Nodes /\ s.removed \subseteq Nodes
    /\ s.ballots \in [Nodes -> SUBSET Nodes] /\ s.leaders \in [Terms -> SUBSET Nodes]
    /\ s.queue \subseteq Msg /\ s.delayed \subseteq Msg /\ s.appliedTerm \in [Nodes->Terms]
    /\ s.contact \in [Clients -> SUBSET Nodes] /\ s.responses \in [Clients -> {"none","success","gone","unavailable"}]
    /\ s.fenced \subseteq Clients /\ s.acceptedRemoved \subseteq Msg /\ s.requests \subseteq Clients
    /\ s.faults \in [Faults -> 0..FaultBudget]

SendConsensus(n, peer, kind) ==
    /\ n \in s.alive /\ peer \in s.voters /\ peer # n
    /\ s.queue = {} /\ (kind = "vote" \/ Profile = "boot")
    /\ n \in s.voters \cup s.removed
    /\ kind = "vote" \/ n \in s.leaders[s.term] \cup s.removed
    /\ LET msg == [from |-> n, to |-> peer, term |-> s.term, kind |-> kind]
       IN /\ msg \notin s.queue \cup s.delayed
          /\ s' = [s EXCEPT !.queue = @ \cup {msg}]
DelayMessage(msg) ==
    /\ Available("delay")
    /\ s' = [s EXCEPT !.delayed = @ \cup {msg}, !.queue = @ \ {msg}, !.faults["delay"] = @ + 1]
DeliverDelayed(msg) ==
    s' = [s EXCEPT !.delayed = @ \ {msg}, !.queue = @ \cup {msg}]
DeliverConsensus(msg) ==
    /\ msg.to \in s.voters \cap s.alive
    /\ LET current == msg.from \in s.voters /\ msg.term = s.term
           accepted == current \/ (msg.from \in s.removed /\ Mutant = "accept_removed_votes" /\ msg.kind = "vote")
       IN s' = [s EXCEPT !.queue = @ \ {msg},
                   !.acceptedRemoved = IF accepted /\ msg.from \in s.removed THEN @ \cup {msg} ELSE @,
                   !.ballots[msg.to] =
                       IF accepted /\ msg.kind = "vote" /\ @ = {} THEN {msg.from} ELSE @,
                   !.appliedTerm[msg.to] = IF Profile = "boot" /\ accepted /\ msg.term >= @ THEN msg.term ELSE @]
VoteForSelf(n) ==
    /\ n \in s.voters \cap s.alive /\ s.ballots[n] = {}
    /\ s' = [s EXCEPT !.ballots[n] = {n}]
BecomeLeader(n) ==
    /\ n \in s.voters \cap s.alive
    /\ LET votes == Cardinality({v \in s.voters : n \in s.ballots[v]})
       IN IF Mutant = "single_vote_quorum" THEN votes >= 1 ELSE 2 * votes > Cardinality(s.voters)
    /\ s' = [s EXCEPT !.leaders[s.term] = @ \cup {n}]
PauseLeader(n) ==
    /\ Profile = "election"
    /\ s.term < 3 /\ n \in s.leaders[s.term] \cap s.alive /\ Available("leaderPause")
    /\ s' = [s EXCEPT !.alive = @ \ {n}, !.term = @ + 1, !.ballots = [v \in Nodes |-> {}], !.faults["leaderPause"] = @ + 1]
CommitVoterReplacement ==
    /\ s.term < 3 /\ Available("voterLeave") /\ s.leaders[s.term] \cap s.alive # {}
    /\ s' = [s EXCEPT !.voters = (@ \ {n1}) \cup {n4}, !.removed = {n1},
                !.term = @ + 1, !.ballots = [v \in Nodes |-> {}], !.faults["voterLeave"] = @ + 1]
DaemonRestart(n) ==
    /\ Profile = "boot"
    /\ Available("restart") /\ (n \in s.removed \/ n \notin s.alive)
    /\ s' = [s EXCEPT !.alive = @ \cup {n}, !.faults["restart"] = @ + 1]
BootPoll(c,n) ==
    /\ Profile = "boot"
    /\ n \in s.alive /\ n \notin s.contact[c]
    /\ n = Endpoint(c) \/ s.responses[c] = "unavailable"
    /\ LET reply == IF n \in s.removed THEN
                        IF Mutant = "relay_leader_gone" THEN "gone" ELSE "unavailable"
                    ELSE IF n \in s.voters THEN "success" ELSE "unavailable"
       IN s' = [s EXCEPT !.contact[c] = @ \cup {n}, !.responses[c] = reply,
                   !.fenced = IF reply = "gone" THEN @ \cup {c} ELSE @]
ForwardProposal(c) ==
    /\ Profile = "election"
    /\ c \notin s.requests /\ s.leaders[s.term] \cap s.alive # {}
    /\ s' = [s EXCEPT !.requests = @ \cup {c}]

Next ==
    \/ \E n,p \in Nodes, kind \in {"vote","append","propose"} : SendConsensus(n,p,kind)
    \/ \E msg \in s.queue : DelayMessage(msg) \/ DeliverConsensus(msg)
    \/ \E msg \in s.delayed : DeliverDelayed(msg)
    \/ \E n \in Nodes : VoteForSelf(n) \/ BecomeLeader(n) \/ PauseLeader(n) \/ DaemonRestart(n)
    \/ \E c \in Clients : ForwardProposal(c) \/ \E n \in Nodes : BootPoll(c,n)
    \/ CommitVoterReplacement \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars

COO003_OneLeaderPerTerm == \A t \in Terms : Cardinality(s.leaders[t]) <= 1
COO017_GoneOnlyAboutCaller == s.fenced = {}
COO018_RemovedVoterSilent == s.acceptedRemoved = {}
=============================================================================
