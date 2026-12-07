# PERF-023 — Autoscaler reaction to a CPU spike

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Autoscaling uses observed utilization and configured cooldown before committed replica changes; Ready follows separately at runtime. [scaling/mod.rs](../../../../../daemon/src/scaling/mod.rs)
- Verification: T5 uses a fake square wave and shortened autoscale cooldown. It asserts bounds, not real cgroup usage-to-Ready latency. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)
- Performance: First added Ready ≤25 s median/40 s max and median ≤k3s.
- Outstanding: Real cached image and pinned CPU load stepping 10→100% with 60 s initial below target, five repetitions and matched HPA/metrics-server run.
- The initial real warm-up measured the first new Ready replica 18.737727 s after measured workload cgroup usage crossed the target. The Python PID 1 warm-up process did not terminate on fixture deletion. The recheck adds a SIGTERM handler to that fixture while keeping the default autoscale interval and requests. [Warm-up](https://github.com/nabedra/container-apps/actions/runs/47731855652/job/146342831349) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
