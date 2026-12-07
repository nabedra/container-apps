# PERF-012 — Scale from 1 to 50 replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Scale updates desired count; scheduling and runtime converge new placements subject to resources and readiness. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: Live step 5 scales 2→3→2. The first hosted driver completed all seven 1→50→1 measurements using HTTP readiness. Median was 9.825126 s, min 8.082928 s and max 31.238641 s. The max exceeded 30 s once. Docker emitted 35 image pull events. A verified cached-only population is still needed. [Scale job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041241)
- Performance: From success to 50th Ready ≤20 s median/30 s max and ≤1.25x k3s median.
- Outstanding: Verify the capacity and no-pull preconditions, then pair the same requests, policy and 1 s readiness probe with k3s for the 1.25× median comparison.
