# PERF-008 — Admin API read and write latency

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: FAIL
- Source: Status/app reads return applied state; blueprint writes propose through Raft and return after apply. Benchmark P4’s repeat body triggers no new revision. [api/admin.rs](../../../../../daemon/src/api/admin.rs)
- Verification: Three real voters constrained to 4 CPUs and 4 GiB each and a fourth verified-TLS driver. After 100 warmups per route, drove 1,000 reads and 600 alternating revision-changing PUTs per endpoint at 20/s. Verified the expected revision on each success and leader assignment. Identical PUTs were sampled separately. [API job at 5f183d4](https://github.com/nabedra/container-apps/actions/runs/47725175594/job/146321663660)
- Performance: All absolute gates pass. Leader p50/p99 status 0.922/1.257 ms, app 0.633/1.028 ms and changing PUT 2.974/3.850 ms. Follower p99 status 1.066 ms, app 0.911 ms, write 3.969 ms. The comparator job repeated those absolute gates with p99 0.973/0.898/3.936 ms (leader) and 1.080/0.920/4.501 ms (follower). [Matched-host attempt at fb1eb96](https://github.com/nabedra/container-apps/actions/runs/47725583487/job/146323013710)
- Matched result: Pinned k3s v1.33.6+k3s1 reached readiness on all three hosted VMs at `6005c1f`. nca's leader changing-write p50/p99 was 3.832/26.692 ms and k3s's was 2.890/17.076 ms. The nca p99 exceeded the 25 ms absolute bound and reached 1.56313× the k3s p99 against the ≤1.0× limit. Leader status/app p99s were 0.950/0.707 ms, follower status/app p99s were 0.899/0.756 ms and follower changing-write p99 was 20.453 ms. These five absolute and comparator gates passed. The runner and per-request timing rows are retained. [Matched hosted test](https://github.com/nabedra/container-apps/actions/runs/47728173739/job/146331172671)
- Outstanding: The matched leader write failed both p99 criteria. Collect request-stage timing to distinguish proposal, durability, apply and response scheduling before choosing a product change.

## Updated matched write timings

The `b1ba2c5` matched HTTPS keepalive replay passed every nca absolute gate. Leader changing-write p50/p99 were 4.982/6.310 ms, and follower changing-write p99 was 7.000 ms. Pinned k3s leader/follower write p99 were 4.215/4.798 ms. The two write ratios were 1.49703× and 1.45894× against ≤1.0×. The four read ratios passed. [All 4,000 reads and 2,400 changing writes](https://github.com/nabedra/container-apps/actions/runs/47788391583/job/146524246155)

The isolated write trace captured all 600 measured revision-changing requests through each nca endpoint. Client p99 was 4.017 ms through the leader and 4.906 ms through the follower. For the six slowest requests through the leader, median time in the leader proposal was 3.582 ms, including 0.902 ms from local append completion to recorded commit, 0.878 ms from recorded commit to apply start and 1.078 ms inside apply. Median origin authorization was 0.067 ms. For the six slowest requests through the follower, median leader proposal was 3.542 ms, forward transport and peer handling outside the proposal were 0.494 ms, and the final wait for local apply was 0.391 ms. The p99s describe the instrumented nca run only. The collector exited on the empty third-voter trace before it launched k3s. [Trace job](https://github.com/nabedra/container-apps/actions/runs/47794784816/job/146545724890) · [Request and stage records](https://github.com/nabedra/container-apps/actions/runs/47794784816/artifacts/16047758566)
