# PERF-014 — Rolling update duration for six replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Replica replacement proceeds through committed generation rollouts and places at most one stateless surge while the next container starts. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: Live step 5 completes a cached nginx roll. Hosted review driver launched one warmup and seven measured cached tag alternations, watching six new Ready instances and confirming every old Docker ID disappeared. [Rollout job at 30b08f5](https://github.com/nabedra/container-apps/actions/runs/47726859702/job/146327040895)
- Performance: New six-replica generation and old containers gone ≤30 s median/45 s max, ≤1.5x k3s rollout median.
- Outstanding: Hosted rollout result pending. Matched k3s deployment with same images, probes and maxSurge 1/maxUnavailable 0 still needed.
