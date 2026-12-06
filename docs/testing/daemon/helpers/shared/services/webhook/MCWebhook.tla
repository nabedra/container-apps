---------------------------- MODULE MCWebhook ----------------------------
(* Model values for TLC. The machines are model values, so that the      *)
(* safety baselines can use them as a symmetry set.                       *)
EXTENDS Webhook, TLC

CONSTANTS m1, m2, m3

MCMachines == {m1, m2, m3}
MCWebhooks == {"h1"}
MCWatchers == {"w1", "w2"}
MCPair == {"h1", "h2"}

\* Safety runs only: the machines are interchangeable.
MCSymmetry == Permutations(MCMachines)
=============================================================================
