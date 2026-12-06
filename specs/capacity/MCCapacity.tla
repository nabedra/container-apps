----------------------------- MODULE MCCapacity -----------------------------
(* Model values for TLC: three machines (m1 a voter and Active, m2 and m3 *)
(* not yet provisioned), three instances (two concurrent shortages).      *)
EXTENDS Capacity, TLC

CONSTANTS m1, m2, m3, d1, d2, d3

MCMachines == {m1, m2, m3}
MCVoters == {m1}
MCInitActive == {m1}
MCInstances == {d1, d2, d3}

\* Safety runs only: instances are interchangeable, and so are m2 and m3.
MCSymmetry == Permutations(MCInstances) \cup Permutations({m2, m3})
=============================================================================
