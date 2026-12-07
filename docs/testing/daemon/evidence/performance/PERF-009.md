# PERF-009 — Mixed mutation load on a small cluster

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Resource PUT, scale, delete and full apply reach committed mutation paths; machine reconcilers then converge runtimes. [api/admin.rs](../../../../../daemon/src/api/admin.rs)
- Verification: T5 tests a larger topology with churn faults. Live baseline tests isolated scale/roll/delete behavior, not the small mixed load. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590) [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Mutations p50 ≤50 ms/p99 ≤300 ms and every response successful; convergence ≤60 s, both p99 and converge ≤1x k3s.
- The repeated warm-up answered 50/50 operations (p50/p99 5.27235/17.83863 ms). After 60 s committed desired image, replica and env settings matched for the inspected apps, but old generations remained Ready or Stopping and new allocations were still Scheduled. The next 100-Ready precondition timed out, so the five measured runs remain missing. [Desired/observed trace](https://github.com/nabedra/container-apps/actions/runs/47733142168/job/146346927040)
- Outstanding: Five eligible seeded 500-mutation runs and the matched k3s schedule. A measured run requires 100 Ready at start and at least 480 operations sent within 20 s.
- The 50-mutation warm-up completed successfully at p50/p99 7.50586/23.18548 ms. Desired-state convergence did not meet the wait, so none of the five measured runs began. The recheck reports the desired and observed generation/replica differences and keeps the same 40/30/20/10 mix and rate. [First run](https://github.com/nabedra/container-apps/actions/runs/47731627213/job/146342100898) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
- The bounded paired replay shares one seed and scheduled operation stream across nca and k3s. Each trial starts a fresh named cohort after the previous containers are confirmed removed, so a warm-up deletion cannot carry stale allocation state into the required 100-Ready start condition. Every timed trial still measures its own convergence after the final answer. [Matched workload](https://github.com/nabedra/container-apps/actions/runs/47744039558)
- The bounded `417bd8e` replay returned all 50 warm-up successes, 5.21417/12.74937 ms p50/p99, and settled at 27.27227 s. The next fresh cohort failed to reach the mandatory 100 Ready instances, so no 500-operation trace qualified. The k3s phase then hit Docker Hub HTTP 429 on the first pinned workload tag. [Terminal mixed workload](https://github.com/nabedra/container-apps/actions/runs/47744039558/job/146381638511)
