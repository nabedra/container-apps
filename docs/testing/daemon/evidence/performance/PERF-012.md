# PERF-012 — Scale from 1 to 50 replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Scale updates desired count; scheduling and runtime converge new placements subject to resources and readiness. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: Live step 5 scales 2→3→2, a smaller unqualified shape. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: From success to 50th Ready ≤20 s median/30 s max and ≤1.25x k3s median.
- Outstanding: Seven measured 1→50→1 runs with preloaded HTTP image/probe, 25-free slots per host and same-run comparator.
