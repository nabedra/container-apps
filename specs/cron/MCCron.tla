------------------------------- MODULE MCCron -------------------------------
(* Model values for TLC. Machines are model values (m1, m2, m3) set in the *)
(* cfg, so that they can form a symmetry set. One cron per baseline (lead *)
(* decision): its two scheduled times are the two concurrent requests.    *)
EXTENDS Cron, TLC

MCCrons == {"c1"}

\* Workloads: the concurrency policy of the cron.
MCPolicyForbid == [c \in MCCrons |-> "forbid"]
MCPolicyReplace == [c \in MCCrons |-> "replace"]
MCPolicyAllow == [c \in MCCrons |-> "allow"]

MCSymmetry == Permutations(Machines)
=============================================================================
