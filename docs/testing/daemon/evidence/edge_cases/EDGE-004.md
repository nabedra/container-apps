# EDGE-004 Exhausted pod CIDR refuses new joins

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`free_block` in machines.rs](../../../../../daemon/src/state/machines.rs#L24), [`register` in machines.rs](../../../../../daemon/src/state/machines.rs#L44), [`remove` in machines.rs](../../../../../daemon/src/state/machines.rs#L198).
- Verification: The allocator walks unused machine blocks before committing a registration; successful removal frees a previously assigned block and preserves a tombstone. Existing lifecycle exercises normal block allocation and departure. [t1_cluster_lifecycle.rs](../../../../../daemon/tests/t1_cluster_lifecycle.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: N/A. Exhaustion and reuse define the limits.
- Verification (2026-12-07 final core follow-up): The two-machine /28 pool had no free /29 blocks. Two attempts to join a third machine exited 1 with conflict, existing machines unchanged and the join-token uses still 2. Measured scope 0.252 s. Free and reuse an allocation block, route through a member and the complete seeded and altered matrix. [Saved local witness](../laptop-followup/core-salvaged-EDGE-004-attempt-1.ndjson)
- Outstanding: Run the exact four /29 block fixture in 20 seeds, verify fifth join refusal and no uses spent, then free and reuse the exact block via another ingress.
