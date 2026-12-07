# EDGE-021 More distinct replicas than machines

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`schedule` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L309), [`allocate` in alloc.rs](../../../../../daemon/src/state/alloc.rs#L405), [`pending_in` in mod.rs](../../../../../daemon/src/scheduler/mod.rs#L417).
- Verification: The distinct-machine constraint is checked during candidate evaluation and again when applying an allocation. Pending ordinals remain represented when no candidate fits. Existing distinct-machine test covers normal placement. [t3_blueprint_and_scheduling.rs](../../../../../daemon/tests/t3_blueprint_and_scheduling.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: The post-uncordon and fifth-node 30-second deadlines have not been measured.
- Verification (2026-12-07 final core follow-up): An 11-replica distinct request yielded four placement assignments on four different machines and seven unassigned Pending instances. Measured scope 0.320 s. Ready finish, downscale, uncordon and additional joins with the prescribed seeded matrix. [Saved local witness](../laptop-followup/core-salvaged-EDGE-021-attempt-1.ndjson)
- Outstanding: Run the full 100-seed transitions across scale down/up, cordon/uncordon and join, plus live fourth replica and dropped-flag control.
