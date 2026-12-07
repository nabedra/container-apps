# PERF-014 — Rolling update duration for six replicas

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Replica replacement proceeds through committed generation rollouts and places at most one stateless surge while the next container starts. [reconciler/mod.rs](../../../../../daemon/src/reconciler/mod.rs)
- Verification: Live step 5 completes a cached nginx tag roll and T4 checks image pinning and old-container removal. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: New six-replica generation and old containers gone ≤30 s median/45 s max, ≤1.5x k3s rollout median.
- Outstanding: Seven tag alternations after warmup at six ready and 1 s readiness, host runtime old/new inventory and same maxSurge/maxUnavailable comparator.
