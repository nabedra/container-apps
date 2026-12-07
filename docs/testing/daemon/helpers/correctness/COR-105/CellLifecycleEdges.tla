-------------------------- MODULE CellLifecycleEdges -------------------------
EXTENDS Integers, FiniteSets, Sequences, LifecycleAudit

CONSTANTS Nodes, Members, Clients, LeaderBudget, PartitionBudget, TrimBudget, Mutant

VARIABLES leader, members, cell, network, faults, audit, expected, review, joinedPair

vars == <<leader, members, cell, network, faults, audit, expected, review, joinedPair>>
Generations == 0..2
EventKinds == {"machine.joined", "machine.ready", "machine.suspected", "machine.lost", "machine.left",
               "cell.degraded", "cell.recovered", "cell.drained"}
Events == [name : EventKinds, subject : Members \cup {0}, version : Generations, edge : 0..PartitionBudget]
EmptyReview == [client |-> 0, node |-> 0, cause |-> "none"]
Pair == <<"machine.joined", "machine.ready">>

Init ==
    /\ leader \in Nodes
    /\ members = [joined |-> {}, reachable |-> {}, allocations |-> {},
                  generation |-> [n \in Members |-> 0], suspicion |-> [n \in Members |-> 0]]
    /\ cell = [degraded |-> FALSE, cycle |-> 0, intent |-> FALSE, drained |-> FALSE,
               beganWithAllocations |-> FALSE, sawOverlap |-> FALSE]
    /\ network = [n \in Members |-> 0]
    /\ faults = [leader |-> 0, partition |-> 0, trim |-> 0]
    /\ audit = EmptyAudit /\ expected = {} /\ review = EmptyReview /\ joinedPair = <<>>

ProjectedCellEdges(next, cause) ==
    LET previousLosses == members.joined \ members.reachable
        remainingLosses == next.joined \ next.reachable
        expectedEdge == CASE previousLosses = {} /\ remainingLosses # {} ->
                                   {Event("cell.degraded", 0, 1, cell.cycle + 1)}
                           [] previousLosses # {} /\ remainingLosses = {} ->
                                   {Event("cell.recovered", 0, 1, cell.cycle)}
                           [] OTHER -> {}
        nowDegraded == remainingLosses # {}
                       /\ ~(cause = "recover" /\ Mutant = "recover_with_member_down")
        nextCycle == IF nowDegraded /\ ~cell.degraded THEN cell.cycle + 1 ELSE cell.cycle
        emitted == CASE nowDegraded /\ ~cell.degraded -> {Event("cell.degraded", 0, 1, nextCycle)}
                     [] ~nowDegraded /\ cell.degraded /\ ~(cause = "leave" /\ Mutant = "skip_recovery_on_leave") ->
                                   {Event("cell.recovered", 0, 1, cell.cycle)}
                     [] OTHER -> {}
    IN [expected |-> expectedEdge, actual |-> emitted, degraded |-> nowDegraded,
        cycle |-> nextCycle, overlap |-> cell.sawOverlap \/ Cardinality(remainingLosses) > 1]

CommitMembershipAndCell(next, cause, machineEvents) ==
    LET projection == ProjectedCellEdges(next, cause)
    IN /\ members' = next
       /\ cell' = [cell EXCEPT !.degraded = projection.degraded, !.cycle = projection.cycle,
                               !.sawOverlap = projection.overlap]
       /\ expected' = expected \cup machineEvents \cup projection.expected
       /\ audit' = AppendEvents(audit, machineEvents \cup projection.actual)

CommitMachineJoined(client, n) ==
    /\ n \notin members.joined /\ members.generation[n] < 2 /\ network[n] = 0
    /\ LET generation == members.generation[n] + 1
           next == [members EXCEPT !.joined = @ \cup {n}, !.reachable = @ \cup {n},
                                  !.generation[n] = generation, !.suspicion[n] = 0]
       IN CommitMembershipAndCell(next, "join", {Event("machine.joined", n, generation, 0),
                                                Event("machine.ready", n, generation, 0)})
    /\ joinedPair' = IF Mutant = "ready_before_join" THEN <<"machine.ready", "machine.joined">> ELSE Pair
    /\ review' = [client |-> client, node |-> n, cause |-> "join"]
    /\ UNCHANGED <<leader, network, faults>>

CommitMachineLeft(client, n) ==
    /\ n \in members.joined \ members.allocations
    /\ LET next == [members EXCEPT !.joined = @ \ {n}, !.reachable = @ \ {n}, !.suspicion[n] = 0]
       IN CommitMembershipAndCell(next, "leave", {Event("machine.left", n, members.generation[n], 0)})
    /\ review' = [client |-> client, node |-> n,
                  cause |-> IF n \in members.reachable THEN "leave" ELSE "leave_unreachable"]
    /\ UNCHANGED <<leader, network, faults, joinedPair>>

PartitionMember(n) ==
    /\ n \in members.reachable /\ network[n] = 0 /\ faults.partition < PartitionBudget
    /\ network' = [network EXCEPT ![n] = faults.partition + 1]
    /\ faults' = [faults EXCEPT !.partition = @ + 1]
    /\ UNCHANGED <<leader, members, cell, audit, expected, review, joinedPair>>

HealMember(n) ==
    /\ network[n] > 0 /\ network' = [network EXCEPT ![n] = 0]
    /\ UNCHANGED <<leader, members, cell, faults, audit, expected, review, joinedPair>>

RecordSuspicion(n) ==
    /\ n \in members.reachable /\ network[n] > 0 /\ members.suspicion[n] # network[n]
    /\ LET hint == Event("machine.suspected", n, members.generation[n], network[n])
           actual == {hint} \cup (IF Mutant = "lost_on_suspicion"
                                 THEN {Event("machine.lost", n, members.generation[n], network[n])} ELSE {})
       IN /\ expected' = expected \cup {hint} /\ audit' = AppendEvents(audit, actual)
    /\ members' = [members EXCEPT !.suspicion[n] = network[n]]
    /\ UNCHANGED <<leader, cell, network, faults, review, joinedPair>>

CommitMachineUnreachable(n) ==
    /\ n \in members.reachable /\ network[n] > 0 /\ members.suspicion[n] = network[n]
    /\ LET next == [members EXCEPT !.reachable = @ \ {n}]
           loss == Event("machine.lost", n, members.generation[n], network[n])
       IN CommitMembershipAndCell(next, "loss", {loss})
    /\ review' = [EmptyReview EXCEPT !.node = n, !.cause = "loss"]
    /\ UNCHANGED <<leader, network, faults, joinedPair>>

CommitMachineReachable(n) ==
    /\ n \in members.joined \ members.reachable /\ network[n] = 0
    /\ LET next == [members EXCEPT !.reachable = @ \cup {n}]
       IN CommitMembershipAndCell(next, "recover", {})
    /\ review' = [EmptyReview EXCEPT !.node = n, !.cause = "recover"]
    /\ UNCHANGED <<leader, network, faults, joinedPair>>

ApplyAllocation(n) ==
    /\ n \in members.reachable \ members.allocations /\ ~cell.intent /\ ~cell.drained
    /\ members' = [members EXCEPT !.allocations = @ \cup {n}]
    /\ UNCHANGED <<leader, cell, network, faults, audit, expected, review, joinedPair>>

ReleaseAllocation(n) ==
    /\ n \in members.allocations /\ members' = [members EXCEPT !.allocations = @ \ {n}]
    /\ UNCHANGED <<leader, cell, network, faults, audit, expected, review, joinedPair>>

RequestCellDrain(client) ==
    /\ ~cell.intent /\ ~cell.drained
    /\ cell' = [cell EXCEPT !.intent = TRUE, !.beganWithAllocations = members.allocations # {}]
    /\ review' = [EmptyReview EXCEPT !.client = client, !.cause = "drain_requested"]
    /\ UNCHANGED <<leader, members, network, faults, audit, expected, joinedPair>>

CompleteCellDrain ==
    /\ ~cell.drained /\ (cell.intent \/ Mutant = "empty_means_drained")
    /\ (members.allocations = {} \/ (Mutant = "loss_means_quiescence" /\ cell.degraded))
    /\ LET drained == Event("cell.drained", 0, 1, 0)
       IN /\ expected' = IF cell.intent /\ members.allocations = {} THEN expected \cup {drained} ELSE expected
          /\ audit' = AppendEvents(audit, {drained})
    /\ cell' = [cell EXCEPT !.drained = TRUE]
    /\ UNCHANGED <<leader, members, network, faults, review, joinedPair>>

RotateLeader ==
    /\ faults.leader < LeaderBudget /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = @ + 1]
    /\ UNCHANGED <<members, cell, network, audit, expected, review, joinedPair>>

TrimEventLog ==
    /\ faults.trim < TrimBudget /\ audit.retained # {}
    /\ faults' = [faults EXCEPT !.trim = @ + 1] /\ audit' = [audit EXCEPT !.retained = {}]
    /\ UNCHANGED <<leader, members, cell, network, expected, review, joinedPair>>

Next ==
    \/ \E c \in Clients, n \in Members : CommitMachineJoined(c, n) \/ CommitMachineLeft(c, n)
    \/ \E n \in Members : PartitionMember(n) \/ HealMember(n) \/ RecordSuspicion(n)
                          \/ CommitMachineUnreachable(n) \/ CommitMachineReachable(n)
                          \/ ApplyAllocation(n) \/ ReleaseAllocation(n)
    \/ \E c \in Clients : RequestCellDrain(c)
    \/ CompleteCellDrain
    \/ RotateLeader
    \/ TrimEventLog

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ leader \in Nodes /\ network \in [Members -> 0..PartitionBudget]
    /\ members \in [joined : SUBSET Members, reachable : SUBSET Members, allocations : SUBSET Members,
                    generation : [Members -> Generations], suspicion : [Members -> 0..PartitionBudget]]
    /\ cell \in [degraded : BOOLEAN, cycle : 0..PartitionBudget, intent : BOOLEAN, drained : BOOLEAN,
                 beganWithAllocations : BOOLEAN, sawOverlap : BOOLEAN]
    /\ faults \in [leader : 0..LeaderBudget, partition : 0..PartitionBudget, trim : 0..TrimBudget]
    /\ expected \subseteq Events /\ audit \in [emitted : SUBSET Events, retained : SUBSET Events, repeated : SUBSET Events]
    /\ review \in [client : Clients \cup {0}, node : Members \cup {0},
                   cause : {"none", "join", "leave", "leave_unreachable", "loss", "recover", "drain_requested"}]
    /\ joinedPair \in Seq(EventKinds)

COR105_OneEventPerTransition ==
    /\ audit.emitted = expected /\ audit.repeated = {}
    /\ cell.degraded = (members.joined \ members.reachable # {})
    /\ cell.drained => cell.intent /\ members.allocations = {}
    /\ joinedPair # <<>> => joinedPair = Pair
    /\ members.reachable \subseteq members.joined /\ members.allocations \subseteq members.joined

FirstRecoveryDoesNotRecoverCell ==
    /\ cell.sawOverlap /\ review.cause = "recover" /\ cell.degraded /\ faults.leader > 0
    /\ Event("cell.recovered", 0, 1, cell.cycle) \notin audit.emitted
LeaveLastUnreachableRecoversCell ==
    /\ cell.sawOverlap /\ review.cause = "leave_unreachable" /\ ~cell.degraded
    /\ Event("cell.recovered", 0, 1, cell.cycle) \in audit.emitted
DrainWaitsForAllocationRelease ==
    /\ cell.drained /\ cell.beganWithAllocations /\ members.allocations = {} /\ faults.trim > 0
RejoinEmitsPairForNewIncarnation ==
    /\ \E n \in Members : {Event("machine.joined", n, 2, 0), Event("machine.ready", n, 2, 0)} \subseteq audit.emitted
    /\ joinedPair = Pair

NotFirstRecoveryDoesNotRecoverCell == ~FirstRecoveryDoesNotRecoverCell
NotLeaveLastUnreachableRecoversCell == ~LeaveLastUnreachableRecoversCell
NotDrainWaitsForAllocationRelease == ~DrainWaitsForAllocationRelease
NotRejoinEmitsPairForNewIncarnation == ~RejoinEmitsPairForNewIncarnation

=============================================================================
