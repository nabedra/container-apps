---------------------------- MODULE MCMembership ----------------------------
(* Model values for TLC. m1 runs nca init; the others join or start enrolled. *)
EXTENDS Membership, TLC

CONSTANTS m1, m2, m3, m4

\* Main and token baselines: init on m1, then m2 and m3 join on one token.
MCMachines3 == {m1, m2, m3}
MCEnrolledInit == <<m1>>
MCVotersInit == {m1}

\* Voters baseline: four machines enrolled, three voters, one lagging standby.
MCMachines4 == {m1, m2, m3, m4}
MCEnrolled4 == <<m1, m2, m3, m4>>
MCVoters3 == {m1, m2, m3}
MCLearners1 == {m4}

MCNone == {}

\* The two joiners are interchangeable (safety runs only).
MCSymmetry == Permutations({m2, m3})
=============================================================================
