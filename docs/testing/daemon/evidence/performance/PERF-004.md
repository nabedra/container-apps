# PERF-004 — Time to init a cluster and join machines

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: `init` commits a one-voter bootstrap; `join` persists identity and activates the enrolled daemon before eligibility. [cluster/mod.rs](../../../../../daemon/src/cluster/mod.rs)
- Verification: Live step 1 initializes m1 and joins m2/m3 (3 ready) without measuring each command-to-eligibility latency. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Init ≤3 s median/5 s max, join ≤5/10 s, both ≤0.5x k3s medians.
- Hosted nca runs seven fresh CLI repetitions after warm-up with preloaded ingress images. Init ends at a successful token write. Each join ends when the machine is joined, reachable and active. Polling uses 100 ms intervals. Matching k3s bootstrap and agent measurements with already imported images are outstanding. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
