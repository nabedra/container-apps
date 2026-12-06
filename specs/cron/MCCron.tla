------------------------------- MODULE MCCron -------------------------------
(* Model values for TLC. Machines are model values (m1, m2, m3) set in the *)
(* cfg, so that they can form a symmetry set; crons are strings.          *)
EXTENDS Cron, TLC

MCCrons == {"c1", "c2"}

\* Workloads: the concurrency policy of each cron.
MCPolicyFR == [c \in MCCrons |-> IF c = "c1" THEN "forbid" ELSE "replace"]
MCPolicyAA == [c \in MCCrons |-> "allow"]
MCPolicyAF == [c \in MCCrons |-> IF c = "c1" THEN "allow" ELSE "forbid"]

MCSymmetry == Permutations(Machines)
=============================================================================
