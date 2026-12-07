# PERF-011 — Pod startup latency with a cached image

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Cached image path is selected by digest. Ready publication follows runtime start and readiness policy. [machine/reconciler.rs](../../../../../daemon/src/machine/reconciler.rs)
- Verification: Live step 2 proves deployment and Ready before further operations; run step timings do not identify per-replica latency or image states. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Cached start p50 ≤2 s/p99 ≤5 s, p99 ≤1.25x k3s.
- Outstanding: 70 repetitions ×3 plus five warmups, exact Ready event arrival and no pull, same image and matched k3s Deployment watch.
