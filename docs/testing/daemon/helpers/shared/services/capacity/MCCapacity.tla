----------------------------- MODULE MCCapacity -----------------------------
(* Model values for TLC: three machines (m1 a voter and Active, m2 and m3 *)
(* not yet provisioned), three instances (two concurrent shortages).      *)
EXTENDS Capacity, TLC

CONSTANTS m1, m2, m3, m4, m5, d1, d2, d3, d4, d5

MCMachines == {m1, m2, m3, m4, m5}
MCVoters == {m1,m2}
MCInitActive == {m1,m2,m3}
MCInstances == {d1,d2,d3,d4,d5}
MCInitAlloc == [d \in MCInstances |-> CASE d=d1 -> m1 [] d=d2 -> m2 [] d=d3 -> m3 [] OTHER -> None]

\* Safety runs only: instances are interchangeable, and so are m2 and m3.
MCSymmetry == Permutations({d4,d5}) \cup Permutations({m4,m5})
=============================================================================
