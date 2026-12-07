------------------------ MODULE MachineIdleEpisodes ------------------------
EXTENDS Integers, FiniteSets

CONSTANTS Nodes, Clients, MaxTick, Timeout, Mutant
VARIABLES leader, capable, active, now, machine, policy, tickets, audit, faults

vars == <<leader, capable, active, now, machine, policy, tickets, audit, faults>>
Times == 0..MaxTick
Episodes == 0..4
Blank == [episode |-> 0, policy |-> 0, since |-> 0]
Earliest == CHOOSE n \in Nodes : \A m \in Nodes : n <= m
Later(a, b) == IF a >= b THEN a ELSE b
Eligible == active /\ machine.reachable /\ ~machine.occupied /\ ~policy.paused
Since == Later(machine.since, policy.since)
Due == Eligible /\ now >= Since + Timeout

Init ==
    /\ leader = Earliest /\ capable = Nodes \ {Earliest} /\ active = FALSE /\ now = 0
    /\ machine = [occupied |-> FALSE, reachable |-> TRUE, episode |-> 0, since |-> 0]
    /\ policy = [version |-> 0, paused |-> FALSE, since |-> 0]
    /\ tickets = [c \in Clients |-> Blank]
    /\ audit = [events |-> [version \in Episodes |-> 0], unsafe |-> FALSE, staleRejected |-> FALSE]
    /\ faults = [leader |-> FALSE, partition |-> FALSE, allocation |-> FALSE]

UpgradeEventPeer(node) ==
    /\ node \notin capable
    /\ capable' = capable \cup {node}
    /\ UNCHANGED <<leader, active, now, machine, policy, tickets, audit, faults>>

ActivateIdleProjection ==
    /\ ~active /\ capable = Nodes
    /\ active' = TRUE
    /\ machine' = [machine EXCEPT !.episode = 1, !.since = now]
    /\ policy' = [policy EXCEPT !.since = now]
    /\ UNCHANGED <<leader, capable, now, tickets, audit, faults>>

AdvanceWallTime ==
    /\ now < MaxTick
    /\ now' = now + 1
    /\ UNCHANGED <<leader, capable, active, machine, policy, tickets, audit, faults>>

Allocate ==
    /\ active /\ ~machine.occupied /\ ~faults.allocation
    /\ machine' = [machine EXCEPT !.occupied = TRUE]
    /\ faults' = [faults EXCEPT !.allocation = TRUE]
    /\ UNCHANGED <<leader, capable, active, now, policy, tickets, audit>>

RemoveLastAllocation ==
    /\ active /\ machine.occupied
    /\ machine' = [machine EXCEPT !.occupied = FALSE, !.episode = @ + 1, !.since = now]
    /\ UNCHANGED <<leader, capable, active, now, policy, tickets, audit, faults>>

CommitPartition ==
    /\ active /\ ~faults.partition
    /\ machine' = [machine EXCEPT !.reachable = FALSE]
    /\ faults' = [faults EXCEPT !.partition = TRUE]
    /\ UNCHANGED <<leader, capable, active, now, policy, tickets, audit>>

CommitRecovery ==
    /\ active /\ ~machine.reachable
    /\ machine' = [machine EXCEPT !.reachable = TRUE, !.episode = @ + 1, !.since = now]
    /\ UNCHANGED <<leader, capable, active, now, policy, tickets, audit, faults>>

PauseOrResume ==
    /\ active /\ policy.version < 2
    /\ policy' = [policy EXCEPT !.version = @ + 1, !.paused = ~@, !.since = now]
    /\ UNCHANGED <<leader, capable, active, now, machine, tickets, audit, faults>>

ReadIdleCandidate(client) ==
    /\ Due /\ tickets[client] = Blank
    /\ tickets' = [tickets EXCEPT ![client] =
          [episode |-> machine.episode, policy |-> policy.version, since |-> Since]]
    /\ UNCHANGED <<leader, capable, active, now, machine, policy, audit, faults>>

CommitIdleObservation(client) ==
    /\ tickets[client] # Blank
    /\ LET seen == tickets[client]
           sameEpisode == seen.episode = machine.episode /\ seen.since = Since
           samePolicy == seen.policy = policy.version
           justified == Due /\ sameEpisode /\ samePolicy
           accepted == IF Mutant = "ignore_committed_idle_interval"
                       THEN Eligible /\ samePolicy /\ now >= seen.since + Timeout
                       ELSE justified
           count == audit.events[machine.episode]
           emitted == accepted /\ (count = 0 \/ (Mutant = "forget_episode_receipt" /\ count = 1))
       IN /\ audit' = [audit EXCEPT
               !.events[machine.episode] = IF emitted THEN @ + 1 ELSE @,
               !.unsafe = @ \/ (emitted /\ ~justified),
               !.staleRejected = @ \/ (faults.leader /\ Eligible /\ ~sameEpisode /\ samePolicy /\ ~accepted)]
          /\ tickets' = [tickets EXCEPT ![client] = Blank]
    /\ UNCHANGED <<leader, capable, active, now, machine, policy, faults>>

RotateLeader ==
    /\ active /\ ~faults.leader /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = TRUE]
    /\ UNCHANGED <<capable, active, now, machine, policy, tickets, audit>>

Next ==
    \/ \E node \in Nodes : UpgradeEventPeer(node)
    \/ ActivateIdleProjection
    \/ AdvanceWallTime
    \/ Allocate
    \/ RemoveLastAllocation
    \/ CommitPartition
    \/ CommitRecovery
    \/ PauseOrResume
    \/ \E client \in Clients : ReadIdleCandidate(client) \/ CommitIdleObservation(client)
    \/ RotateLeader

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ leader \in Nodes /\ capable \subseteq Nodes /\ active \in BOOLEAN /\ now \in Times
    /\ machine \in [occupied : BOOLEAN, reachable : BOOLEAN, episode : Episodes, since : Times]
    /\ policy \in [version : 0..2, paused : BOOLEAN, since : Times]
    /\ tickets \in [Clients -> [episode : Episodes, policy : 0..2, since : Times]]
    /\ audit \in [events : [Episodes -> 0..2], unsafe : BOOLEAN, staleRejected : BOOLEAN]
    /\ faults \in [leader : BOOLEAN, partition : BOOLEAN, allocation : BOOLEAN]

COR105_ContinuousIdle == ~audit.unsafe
COR105_IdleOncePerEpisode == \A episode \in Episodes : audit.events[episode] <= 1
StaleCandidateRejectedAfterFailover == audit.staleRejected
NotStaleCandidateRejectedAfterFailover == ~StaleCandidateRejectedAfterFailover
=============================================================================
