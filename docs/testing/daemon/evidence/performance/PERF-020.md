# PERF-020 — Job start latency versus k3s and Nomad

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Job creation commits run identity; scheduler dispatch and Docker startup are subsequent operations. [jobs/mod.rs](../../../../../daemon/src/jobs/mod.rs)
- Verification: Live step 8 proves one short job completes, and T6 retries/timeouts across attempts. No host start nanosecond series. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: Start p50≤1.5 s/p99≤3 s; p99 ≤1x k3s and ≤1.5x Nomad.
- The second fixture completed all 200 one-attempt measured jobs and collected min/p50/p99/max 0.683390/0.863962/1.039935/1.040661 s. The timing bounds passed and the no-pull precondition failed because the runtime recorded one image pull. [Hosted job samples](https://github.com/nabedra/container-apps/actions/runs/47733256182/job/146347280042)
- Outstanding: Paired pinned k3s and Nomad comparators. nca has a qualifying cached-only absolute measurement.
- A real Docker event observer correlates one-attempt jobs with nanosecond `docker inspect` start times and verified zero exit codes. The first fixture used a BusyBox default command for the warm-up pod and never reached Ready. The corrected warm-up keeps a SIGTERM-aware process running. [First attempt](https://github.com/nabedra/container-apps/actions/runs/47732291272/job/146344216772) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733256182)
- The paired Nomad attempt measured 200 nca jobs from Docker's start timestamp with zero pulls. Min/p50/p99/max were 1.185429/1.372224/1.546892/1.555751 s, within absolute bounds. The fresh Nomad fleet formed its quorum and accepted registrations but did not complete all 210 warmup and measured Batch allocations. No Nomad percentile qualified. [Pinned Nomad attempt](https://github.com/nabedra/container-apps/actions/runs/47735394965/job/146354140847)
- The pinned k3s-only companion completed 200 Jobs following 10 warmups with preloaded immutable BusyBox, `imagePullPolicy: Never`, one successful attempt and the actual containerd nanosecond start. Min/p50/p99/max were 0.403202/0.417425/0.469764/0.479744 s. The separate cached-only nca job is documented above, so this evidence does not establish a same-run ratio. [K3s runtime samples](https://github.com/nabedra/container-apps/actions/runs/47742927802/job/146378082810)
