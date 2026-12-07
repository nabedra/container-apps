# PERF-008 — Admin API read and write latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Status/app reads return applied state; blueprint writes propose through Raft and return after apply. Benchmark P4’s repeat body triggers no new revision. [api/admin.rs](../../../../../daemon/src/api/admin.rs)
- Verification: P4 measured 200 sequential GET status 0.2/0.5 ms p50/p99, 200 identical PUT 2.2/3.0 ms; no errors. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: GET leader p50/p99 ≤1/3 ms, follower p99 ≤5 ms; changing PUT leader ≤10/25 ms, follower p99 ≤35 ms; every p99 ≤1x k3s.
- Outstanding: Verified write revisions, GET app route, true constant 20/s open loop, leader/follower stable, 1,000 reads/600 writes each and same-run k3s ConfigMaps.
