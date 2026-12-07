# PERF-020 — Job start latency versus k3s and Nomad

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: Job creation commits run identity; scheduler dispatch and Docker startup are subsequent operations. [jobs/mod.rs](../../../../../daemon/src/jobs/mod.rs)
- Verification: Live step 8 proves one short job completes, and T6 retries/timeouts across attempts. No host start nanosecond series. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) [Fault baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621397)
- Performance: Start p50≤1.5 s/p99≤3 s; p99 ≤1x k3s and ≤1.5x Nomad.
- Outstanding: 200 successful single-attempt jobs per implementation at 1/s with preloaded image, runtime start timestamps and pinned counterparts.
- A real Docker event observer correlates one-attempt jobs with nanosecond `docker inspect` start times and verified zero exit codes. The first fixture used a BusyBox default command for the warm-up pod and never reached Ready. The corrected warm-up keeps a SIGTERM-aware process running. [First attempt](https://github.com/nabedra/container-apps/actions/runs/47732291272/job/146344216772) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733256182)
