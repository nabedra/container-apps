---------------------------- MODULE MCBlueprint ----------------------------
(* Model values for TLC. Resources and clients are strings so traces name  *)
(* them. r1 and r2 are pods (r1 references the secret), r3 a volume.       *)
EXTENDS Blueprint, TLC

CONSTANTS m1,m2,m3

MCMachines == {m1,m2,m3}
MCInitial1 == {m1}
MCInitial2 == {m2}
MCInitial3 == {m3}
MCSuccessor == [m \in MCMachines |-> IF m = m1 THEN m2 ELSE IF m = m2 THEN m3 ELSE m1]
MCR == {"r1", "r2", "r3"}
MCPods == {"r1", "r2"}
MCVols == {"r3"}
MCC == {"c1", "c2"}
MCIngress == [c \in MCC |-> IF c = "c1" THEN m1 ELSE m2]
MCSecretRefs == {"r1"}
MCReps == {2}

P(i, n) == [img |-> i, rep |-> n, keep |-> FALSE]
V(b) == [img |-> 0, rep |-> 0, keep |-> b]
Bp(a, b, v) == [r \in MCR |-> IF r = "r1" THEN a ELSE IF r = "r2" THEN b ELSE v]

\* Revision 1 and revision 2 (the committed state): r1's image changed.
MCBP0 == Bp(P(1, 1), P(1, 1), V(TRUE))
MCBP1 == Bp(P(2, 1), P(1, 1), V(TRUE))
\* BPA changes r1's image back and omits r2 and the volume; BPB sets the
\* volume's retain to false.
MCBPA == Bp(P(1, 1), Absent, Absent)
MCBPB == Bp(P(2, 1), P(1, 1), V(FALSE))
MCBlueprints == {MCBP1, MCBPA, MCBPB}

\* Workload: c1 plans and applies or rolls back; c2 applies, scales or rotates.
MCKinds == [c \in MCC |-> IF c = "c1" THEN {"apply", "rollback"}
                          ELSE {"apply", "scale"}]
MCReplayKinds == [c \in MCC |-> {"apply"}]
MCReplayBlueprints == {MCBPA}
MCRetentionKinds == [c \in MCC |-> IF c = "c1" THEN {"apply", "rollback"} ELSE {"apply"}]
MCRetentionBlueprints == {MCBP1, MCBPA}
MCRotations == [c \in MCC |-> {"secret"}]
MCSecrets == [c \in MCC |-> IF c = "c1" THEN {"apply"} ELSE {"secret"}]
=============================================================================
