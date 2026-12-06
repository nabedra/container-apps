--------------------------- MODULE CronActivation ---------------------------
EXTENDS Naturals, FiniteSets

CONSTANT Mutant

Nodes == {1,2,3}
Applier == {1,2,3}
NoLeader == 0
VARIABLES capable, activated, leader, stagedLegacy, generation, recorded
vars == <<capable, activated, leader, stagedLegacy, generation, recorded>>

Init ==
    /\ capable = {}
    /\ activated = FALSE
    /\ leader = 1
    /\ stagedLegacy = FALSE
    /\ generation = 0
    /\ recorded = {}

UpgradeApplier(n) ==
    /\ n \in Applier \ capable
    /\ capable' = capable \cup {n}
    /\ UNCHANGED <<activated, leader, stagedLegacy, generation, recorded>>

Elect(n) ==
    /\ n \in Nodes \ {leader}
    /\ ~activated \/ n \in capable
    /\ leader' = n
    /\ UNCHANGED <<capable, activated, stagedLegacy, generation, recorded>>

LoseLeader ==
    /\ leader # NoLeader
    /\ leader' = NoLeader
    /\ UNCHANGED <<capable, activated, stagedLegacy, generation, recorded>>

SubmitLegacy ==
    /\ ~activated /\ leader # NoLeader /\ ~stagedLegacy
    /\ stagedLegacy' = TRUE
    /\ UNCHANGED <<capable, activated, leader, generation, recorded>>

\* Serialization at apply makes staged generation-zero requests harmless if
\* they land after activation. Generation one begins at the activation floor.
CommitLegacy ==
    /\ stagedLegacy /\ leader # NoLeader
    /\ stagedLegacy' = FALSE
    /\ recorded' = IF ~activated \/ Mutant = "apply_legacy_after_flip"
                   THEN recorded \cup {"legacy"} ELSE recorded
    /\ UNCHANGED <<capable, activated, leader, generation>>

Activate ==
    /\ leader \in capable /\ ~activated
    /\ IF Mutant = "activate_with_quorum_only"
       THEN Cardinality(capable) >= 2 ELSE capable = Applier
    /\ activated' = TRUE /\ generation' = 1
    /\ UNCHANGED <<capable, leader, stagedLegacy, recorded>>

CommitPreserved ==
    /\ activated /\ leader # NoLeader
    /\ recorded' = recorded \cup {"preserved"}
    /\ UNCHANGED <<capable, activated, leader, stagedLegacy, generation>>

Next ==
    \/ \E n \in Nodes : UpgradeApplier(n) \/ Elect(n)
    \/ LoseLeader \/ SubmitLegacy \/ CommitLegacy \/ Activate \/ CommitPreserved
    \/ UNCHANGED vars
Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ capable \subseteq Applier /\ activated \in BOOLEAN
    /\ leader \in Nodes \cup {NoLeader} /\ stagedLegacy \in BOOLEAN
    /\ generation \in {0,1} /\ recorded \subseteq {"legacy","preserved"}

FT031_AllAppliersSupportActivatedProtocol ==
    activated => (capable = Applier /\ generation = 1)

FT031_LegacyCannotConsumeActiveObligations ==
    [][activated => ("legacy" \in recorded' => "legacy" \in recorded)]_vars
=============================================================================
