# PERF-008 — Admin API read and write latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Status/app reads return applied state; blueprint writes propose through Raft and return after apply. Benchmark P4’s repeat body triggers no new revision. [api/admin.rs](../../../../../daemon/src/api/admin.rs)
- Verification: Three real voters constrained to 4 CPUs and 4 GiB each and a fourth verified-TLS driver. After 100 warmups per route, drove 1,000 reads and 600 alternating revision-changing PUTs per endpoint at 20/s. Verified the expected revision on each success and leader assignment. Identical PUTs were sampled separately. [API job at 5f183d4](https://github.com/nabedra/container-apps/actions/runs/47725175594/job/146321663660)
- Performance: All absolute gates pass. Leader p50/p99 status 0.922/1.257 ms, app 0.633/1.028 ms and changing PUT 2.974/3.850 ms. Follower p99 status 1.066 ms, app 0.911 ms, write 3.969 ms. The comparator job repeated those absolute gates with p99 0.973/0.898/3.936 ms (leader) and 1.080/0.920/4.501 ms (follower). [Matched-host attempt at fb1eb96](https://github.com/nabedra/container-apps/actions/runs/47725583487/job/146323013710)
- Outstanding: After verified pinned release assets, first k3s embedded-etcd server timed out at /readyz in 150 s. Exact startup fault needs retained journal and setup output. No k3s ConfigMap p99 exists for the required ratios.
