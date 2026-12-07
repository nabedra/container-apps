# PERF-012 — Scale from 1 to 50 replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Scale updates desired count; scheduling and runtime converge new placements subject to resources and readiness. [scheduler/mod.rs](../../../../../daemon/src/scheduler/mod.rs)
- Verification: Live step 5 scales 2→3→2. Hosted review driver launched one warmup and seven measured 1→50→1 repetitions with HTTP readiness, spare capacity, Ready arrival and previous-generation container removal checks. [Scale job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327041241)
- Performance: From success to 50th Ready ≤20 s median/30 s max and ≤1.25x k3s median.
- Outstanding: Hosted scale result pending. Matched k3s scale and 1.25× median comparison still needed.
