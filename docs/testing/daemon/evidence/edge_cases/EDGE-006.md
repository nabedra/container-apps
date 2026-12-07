# EDGE-006 Leaving the machine serving the request

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`machine_action` in admin.rs](../../../../../daemon/src/api/admin.rs#L2341), [`leavable` in mod.rs](../../../../../daemon/src/reconciler/mod.rs#L116), [`decide_after` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L822).
- Verification: Leave returns the committed state transition before reconciliation stops workloads and removes an eligible member. A leaving voter depends on replacement feasibility. T1 covers leave and promotion paths in an in-process cluster. [t1_cluster_lifecycle.rs](../../../../../daemon/tests/t1_cluster_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No five-second acceptance and 120-second cleanup observations through each node's own live socket.
- Verification (2026-12-07 final core follow-up): The fixture had Scheduled and Pending replicas after 54 s. No self-leave call was sent. Measured scope 54.237 s. Two live roles with two Ready workloads and CLI acceptance, drain, relocation and final state. [Saved local witness](../laptop-followup/core-salvaged-EDGE-006-attempt-1.ndjson)
- Outstanding: Run the one-voter and one-standby departure from their own shell with 5 live machines, verify the exact command and final state from another node.
