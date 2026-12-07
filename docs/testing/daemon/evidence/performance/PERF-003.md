# PERF-003 — Idle voter memory and CPU versus servers

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Leader tasks for reconciliation, placement, capacity, events and renewal only run with current term ownership; Raft polling is separate. [leader.rs](../../../../../daemon/src/leader.rs)
- Verification: Baseline P4 gives 58,548 KiB at one machine after activity, without proving continuous leader and ten Ready instances during a five-minute idle interval. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Leader p95 ≤112 MiB and CPU ≤2% core, ratios ≤0.25/0.5x k3s and ≤1x Nomad.
- Outstanding: Three pinned 4 CPU/4 GiB fleets with 1,000 prior committed writes and exact counted processes, 300 RSS and CPU samples per implementation.
- The hosted nca driver checks a 1,000-revision increase, holds ten Ready allocations on the measured leader, and samples the daemon service cgroup after a two-minute warm-up. It checks the leader journal for a term transition during collection. [Hosted measurements](https://github.com/nabedra/container-apps/actions/runs/47729180297)
