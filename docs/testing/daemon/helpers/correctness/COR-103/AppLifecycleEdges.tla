-------------------------- MODULE AppLifecycleEdges --------------------------
EXTENDS Integers, FiniteSets, LifecycleAudit

CONSTANTS Nodes, Workers, Clients, LeaderBudget, StatusBudget, ReplacementBudget, TrimBudget, Mutant

VARIABLES leader, capable, active, app, allocation, status, failed, reconciled,
          audit, expected, faults, attempt

vars == <<leader, capable, active, app, allocation, status, failed, reconciled,
          audit, expected, faults, attempt>>
Versions == 1..2
AllocationVersions == 1..(1 + ReplacementBudget)
Modes == {"running", "zero", "stopped"}
Statuses == {"pending", "ready", "failed"}
Kinds == {"app.ready", "app.degraded", "app.stopped", "blueprint.applied", "blueprint.failed", "blueprint.reconciled"}
Events == [name : Kinds, subject : {"app"}, version : Versions, edge : 0..StatusBudget]
AppEvent(kind, version, edge) == Event(kind, "app", version, edge)
NoAttempt == [node |-> 0, client |-> 0, revision |-> 0, allocatedAt |-> 0, decision |-> "none"]

Init ==
    /\ leader \in Nodes /\ capable = Workers /\ active = FALSE
    /\ app = [version |-> 1, mode |-> "running", wasReady |-> FALSE, cycle |-> 0, retiring |-> FALSE]
    /\ allocation = [n \in Workers |-> 1] /\ status = [n \in Workers |-> "pending"]
    /\ failed = {} /\ reconciled = {} /\ audit = EmptyAudit /\ expected = {}
    /\ faults = [leader |-> 0, status |-> 0, replace |-> 0, trim |-> 0]
    /\ attempt = NoAttempt

AllReady(mode, rows) == mode = "running" /\ \A n \in Workers : rows[n] = "ready"
ObservedFailure(rows) == \E n \in Workers : rows[n] = "failed"

\* The audit oracle derives causes from the committed before/after facts.
ExpectedEdges(nextStatus, retiring) ==
    LET before == AllReady(app.mode, status)
        after == AllReady(app.mode, nextStatus)
        ready == IF ~before /\ after THEN {AppEvent("app.ready", app.version, app.cycle + 1)} ELSE {}
        degraded == IF before /\ ~after THEN {AppEvent("app.degraded", app.version, app.cycle)} ELSE {}
        failure == IF ObservedFailure(nextStatus) /\ app.version \notin failed \cup reconciled
                   THEN {AppEvent("blueprint.failed", app.version, 0)} ELSE {}
        convergence == IF after /\ ~retiring /\ app.version \notin reconciled
                       THEN {AppEvent("blueprint.reconciled", app.version, 0)} ELSE {}
    IN ready \cup degraded \cup failure \cup convergence

DeriveCommittedEdges(nextStatus, retiring, valid) ==
    LET ready == AllReady(app.mode, nextStatus)
        cycle == IF ready /\ ~app.wasReady THEN app.cycle + 1 ELSE app.cycle
        readyEvent == IF ready /\ ~app.wasReady THEN {AppEvent("app.ready", app.version, cycle)} ELSE {}
        degradedEvent == IF app.wasReady /\ ~ready /\ Mutant # "omit_degraded"
                         THEN {AppEvent("app.degraded", app.version, cycle)} ELSE {}
        markFailure == ObservedFailure(nextStatus) /\ app.version \notin failed \cup reconciled
        markConvergence == ready /\ (~retiring \/ Mutant = "ignore_retiring_allocations") /\ app.version \notin reconciled
                           /\ (app.version \notin failed \/ Mutant # "failure_blocks_reconcile")
        observed == readyEvent \cup degradedEvent
                    \cup (IF markFailure THEN {AppEvent("blueprint.failed", app.version, 0)} ELSE {})
                    \cup (IF markConvergence THEN {AppEvent("blueprint.reconciled", app.version, 0)} ELSE {})
    IN /\ status' = nextStatus
       /\ app' = [app EXCEPT !.wasReady = ready, !.cycle = cycle, !.retiring = retiring]
       /\ expected' = IF valid THEN expected \cup ExpectedEdges(nextStatus, retiring) ELSE expected
       /\ audit' = AppendEvents(audit, observed)
       /\ failed' = IF markFailure THEN failed \cup {app.version} ELSE failed
       /\ reconciled' = IF markConvergence THEN reconciled \cup {app.version} ELSE reconciled

UpgradeVoter(n) ==
    /\ n \notin capable /\ capable' = capable \cup {n}
    /\ UNCHANGED <<leader, active, app, allocation, status, failed, reconciled, audit, expected, faults, attempt>>

ActivateLifecycleEdges ==
    /\ ~active /\ (capable = Nodes \/ Mutant = "premature_activation") /\ active' = TRUE
    /\ UNCHANGED <<leader, capable, app, allocation, status, failed, reconciled, audit, expected, faults, attempt>>

ApplyBlueprint(client, mode) ==
    /\ active /\ app.version = 1
    /\ LET revision == app.version + 1
           changes == {AppEvent("blueprint.applied", revision, 0)}
                      \cup (IF mode = "stopped" /\ app.mode = "running" THEN {AppEvent("app.stopped", revision, 0)} ELSE {})
           actual == changes \cup (IF mode # "running" /\ Mutant = "vacuous_app_ready"
                                    THEN {AppEvent("app.ready", revision, 1)} ELSE {})
       IN /\ app' = [version |-> revision, mode |-> mode, wasReady |-> FALSE, cycle |-> 0,
                      retiring |-> mode = "running"]
          /\ status' = [n \in Workers |-> "pending"]
          /\ expected' = expected \cup changes /\ audit' = AppendEvents(audit, actual)
    /\ attempt' = [NoAttempt EXCEPT !.client = client, !.decision = "blueprint"]
    /\ UNCHANGED <<leader, capable, active, allocation, failed, reconciled, faults>>

ApplyAllocationStatus(client, node, revision, allocatedAt, report) ==
    /\ active /\ app.mode = "running" /\ faults.status < StatusBudget
    /\ LET current == revision = app.version /\ allocatedAt = allocation[node]
           admitted == current \/ Mutant = "accept_stale_status"
       IN /\ attempt' = [node |-> node, client |-> client, revision |-> revision, allocatedAt |-> allocatedAt,
                          decision |-> IF admitted THEN "accepted" ELSE "stale"]
          /\ IF admitted THEN DeriveCommittedEdges([status EXCEPT ![node] = report], app.retiring, current)
             ELSE UNCHANGED <<app, status, expected, audit, failed, reconciled>>
    /\ faults' = [faults EXCEPT !.status = @ + 1]
    /\ UNCHANGED <<leader, capable, active, allocation>>

ApplyAllocationReplacement(node) ==
    /\ active /\ app.mode = "running" /\ faults.replace < ReplacementBudget
    /\ allocation' = [allocation EXCEPT ![node] = @ + 1]
    /\ DeriveCommittedEdges([status EXCEPT ![node] = "pending"], app.retiring, TRUE)
    /\ faults' = [faults EXCEPT !.replace = @ + 1] /\ attempt' = NoAttempt
    /\ UNCHANGED <<leader, capable, active>>

ApplyLastRetiringRelease ==
    /\ active /\ app.retiring
    /\ DeriveCommittedEdges(status, FALSE, TRUE)
    /\ UNCHANGED <<leader, capable, active, allocation, faults, attempt>>

ElectLeader ==
    /\ faults.leader < LeaderBudget /\ leader' \in Nodes \ {leader}
    /\ faults' = [faults EXCEPT !.leader = @ + 1]
    /\ UNCHANGED <<capable, active, app, allocation, status, failed, reconciled, audit, expected, attempt>>

TrimEventLog ==
    /\ faults.trim < TrimBudget /\ audit.retained # {}
    /\ faults' = [faults EXCEPT !.trim = @ + 1] /\ audit' = [audit EXCEPT !.retained = {}]
    /\ UNCHANGED <<leader, capable, active, app, allocation, status, failed, reconciled, expected, attempt>>

Next ==
    \/ \E n \in Nodes : UpgradeVoter(n)
    \/ ActivateLifecycleEdges
    \/ \E c \in Clients, mode \in Modes : ApplyBlueprint(c, mode)
    \/ \E c \in Clients, n \in Workers, revision \in Versions,
          allocatedAt \in AllocationVersions, report \in Statuses : ApplyAllocationStatus(c, n, revision, allocatedAt, report)
    \/ \E n \in Workers : ApplyAllocationReplacement(n)
    \/ ApplyLastRetiringRelease
    \/ ElectLeader
    \/ TrimEventLog

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ leader \in Nodes /\ capable \subseteq Nodes /\ active \in BOOLEAN
    /\ app \in [version : Versions, mode : Modes, wasReady : BOOLEAN, cycle : 0..StatusBudget, retiring : BOOLEAN]
    /\ allocation \in [Workers -> AllocationVersions] /\ status \in [Workers -> Statuses]
    /\ failed \subseteq Versions /\ reconciled \subseteq Versions /\ expected \subseteq Events
    /\ audit \in [emitted : SUBSET Events, retained : SUBSET Events, repeated : SUBSET Events]
    /\ faults \in [leader : 0..LeaderBudget, status : 0..StatusBudget, replace : 0..ReplacementBudget, trim : 0..TrimBudget]
    /\ attempt \in [node : Workers \cup {0}, client : Clients \cup {0}, revision : Versions \cup {0},
                    allocatedAt : AllocationVersions \cup {0}, decision : {"none", "blueprint", "accepted", "stale"}]

COR103_CommittedAppAndBlueprintEdges ==
    /\ active => capable = Nodes
    /\ audit.emitted = expected /\ audit.repeated = {}
    /\ app.wasReady = AllReady(app.mode, status)
    /\ attempt.decision = "accepted" => attempt.revision = app.version /\ attempt.allocatedAt = allocation[attempt.node]

DegradedThenReady ==
    /\ AppEvent("app.degraded", 1, 1) \in audit.emitted /\ AppEvent("app.ready", 1, 2) \in audit.emitted
    /\ faults.leader > 0
FailureThenReconciled == {AppEvent("blueprint.failed", 1, 0), AppEvent("blueprint.reconciled", 1, 0)} \subseteq audit.emitted
WaitsForRetiringAllocation ==
    /\ app.version = 2 /\ app.retiring /\ app.wasReady
    /\ AppEvent("blueprint.reconciled", 2, 0) \notin audit.emitted
OldAllocationRejected ==
    /\ faults.replace > 0 /\ attempt.decision = "stale" /\ attempt.revision = app.version
    /\ attempt.allocatedAt # allocation[attempt.node]
StopDoesNotDegrade ==
    /\ AppEvent("app.ready", 1, 1) \in audit.emitted /\ app.mode = "stopped"
    /\ AppEvent("app.stopped", 2, 0) \in audit.emitted /\ AppEvent("app.degraded", 1, 1) \notin audit.emitted

NotDegradedThenReady == ~DegradedThenReady
NotFailureThenReconciled == ~FailureThenReconciled
NotWaitsForRetiringAllocation == ~WaitsForRetiringAllocation
NotOldAllocationRejected == ~OldAllocationRejected
NotStopDoesNotDegrade == ~StopDoesNotDegrade

=============================================================================
