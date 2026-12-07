# EDGE-002 Two-machine cluster uses both machines

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`decide_after` in mod.rs](../../../../../daemon/src/cluster/mod.rs#L822), [`relay_to_voter` in admin.rs](../../../../../daemon/src/api/admin.rs#L341), [`schedule` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L309).
- Verification: The membership planner can leave the second machine outside the voting set; its changes relay to a voter, and scheduling uses eligible workload capacity independently. Existing tests exercise earlier enrollment and placement on nonvoters. [t1_cluster_lifecycle.rs](../../../../../daemon/tests/t1_cluster_lifecycle.rs), [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No live 120-second Ready and relayed write-to-read measurements in exactly two VMs.
- Verification (2026-12-07 final core follow-up): A one-voter and one-member cluster reached two Ready distinct replicas and four Ready spread replicas, two per machine. A member scale returned 200 and both subsequent reads agreed on one replica. Measured scope 2.637 s. Independent member apply, secret and job writes plus the voter-only scheduling control. [Saved local witness](../laptop-followup/core-salvaged-EDGE-002-attempt-1.ndjson)
- Outstanding: Run both requested pods, all second-node write kinds through each transport and compare next reads with voter responses.
