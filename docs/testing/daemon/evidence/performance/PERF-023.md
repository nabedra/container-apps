# PERF-023 — Autoscaler reaction to a CPU spike

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Autoscaling uses observed utilization and configured cooldown before committed replica changes; Ready follows separately at runtime. [scaling/mod.rs](../../../../../daemon/src/scaling/mod.rs)
- Verification: T5 uses a fake square wave and shortened autoscale cooldown. It asserts bounds, not real cgroup usage-to-Ready latency. [Canonical T5 at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621590)
- Performance: First added Ready ≤25 s median/40 s max and median ≤k3s.
- All five repetitions used the preloaded digest, two original Ready replicas and 60 one-second observations below 100 mCPU. The load generator targeted 20 and 200 mCPU. Measured cgroup means were 35.2–35.6 mCPU (17.6–17.8% of the 200 mCPU request) in the low phase and near 200 mCPU in the high phase. First added Ready min/median/max were 11.577638/25.022216/26.078528 s. The measured median exceeded 25 s without rounding. [Hosted cgroup samples](https://github.com/nabedra/container-apps/actions/runs/47733142168/job/146346927096)
- Outstanding: The exact 10%-CPU low-phase stimulus and the matched bundled k3s HPA/metrics-server run. The controller crossing was measured below and above target, and the low-phase cgroup measurements include the fixture observation calls.
- The initial real warm-up measured the first new Ready replica 18.737727 s after measured workload cgroup usage crossed the target. The Python PID 1 warm-up process did not terminate on fixture deletion. The recheck adds a SIGTERM handler to that fixture while keeping the default autoscale interval and requests. [Warm-up](https://github.com/nabedra/container-apps/actions/runs/47731855652/job/146342831349) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733142168)
- The matched HPA replay samples CPU cgroups from the machine rather than executing the sampler inside the workload cgroup. Both products begin with two replicas and the same pinned CPU step fixture, with the k3s arm using bundled metrics-server and default HPA timing. It retains each raw usage observation and first added Ready time. [Paired HPA](https://github.com/nabedra/container-apps/actions/runs/47743320678)
