----------------------------- MODULE MCCapacity -----------------------------
(* Five pool identities, three initially active, with two pending demands. *)
(* not yet provisioned), three instances (two concurrent shortages).      *)
EXTENDS Capacity, TLC

CONSTANTS m1, m2, m3, m4, m5, d1, d2, d3, d4, d5

MCMachines == {m1, m2, m3, m4, m5}
MCVoters == {m1,m2}
MCInitActive == {m1,m2,m3}
MCInstances == {d1,d2,d3,d4,d5}
MCInitAlloc == [d \in MCInstances |-> CASE d=d1 -> m1 [] d=d2 -> m2 [] d=d3 -> m3 [] OTHER -> None]

\* These relabelings preserve the initial allocation and voter roles.
Swap(x, a, b) == IF x = a THEN b ELSE IF x = b THEN a ELSE x
Rename(x, flags) ==
    LET spareDemand == IF flags[1] THEN Swap(x, d4, d5) ELSE x
        spareMachine == IF flags[2] THEN Swap(spareDemand, m4, m5) ELSE spareDemand
    IN IF flags[3] THEN Swap(Swap(spareMachine, m1, m2), d1, d2) ELSE spareMachine
MCSymmetry ==
    {[x \in MCMachines \cup MCInstances |-> Rename(x, flags)] :
        flags \in BOOLEAN \X BOOLEAN \X BOOLEAN}
=============================================================================
