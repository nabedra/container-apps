# PERF-009 — Mixed mutation load on a small cluster

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Resource PUT, scale, delete and full apply reach committed mutation paths; machine reconcilers then converge runtimes. [api/admin.rs](../../../../../daemon/src/api/admin.rs)
- Verification: T5 tests a larger topology with churn faults. Live baseline tests isolated scale/roll/delete behavior, not the small mixed load. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590) [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Mutations p50 ≤50 ms/p99 ≤300 ms and every response successful; convergence ≤60 s, both p99 and converge ≤1x k3s.
- Outstanding: 100 Ready, exact 40/30/20/10% mix across five runs, 480+ per 20 s each, convergence by desired generations and matched Deployment workload.
