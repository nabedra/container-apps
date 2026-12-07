# PERF-016 — Overlay throughput and latency versus host

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: VXLAN peer routes are installed by the view plan; traffic still crosses rendered policy rules in `net/policy.rs`. [net/overlay.rs](../../../../../daemon/src/net/overlay.rs)
- Verification: Baseline proves real cross-machine allowed traffic but records neither throughput nor packet counters. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Overlay ≥0.6/0.7x host throughput at 1/4 streams, p50≤host+50µs/p99≤host+150µs, ≥Swarm throughput and ≤Swarm p99.
- Outstanding: Pinned iperf3/TCP ping-pong, exact host/overlay/Swarm runs, rising device counters and both MTUs recorded.
