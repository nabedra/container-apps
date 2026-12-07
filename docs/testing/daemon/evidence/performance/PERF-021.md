# PERF-021 — Cron firing delay with twenty crons

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: The cron sweep records due instances then jobs schedule their first attempts; runtime clocks and replay affects actual start timing. [jobs/mod.rs](../../../../../daemon/src/jobs/mod.rs)
- Verification: FT-031 established bounded recording in the simulators; live step 8 sees one real cron fire. Neither gives twenty aligned simultaneous runtime start times. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Scheduled-to-start p50≤2 s/p99≤4 s, none early, p99 ≤k3s.
- Outstanding: Twenty aligned minute crons for ten measured mins per product, exactly 200 first-attempt timestamps and matching k3s CronJobs.
- A hosted real-runtime test joins 10 UTC minute batches for 20 schedules with each container's inspected start and successful single exit. The first fixture did not reach Ready in its BusyBox cache warm-up and produced no cron times. The corrected fixture starts an explicit SIGTERM-aware warm-up process. [First attempt](https://github.com/nabedra/container-apps/actions/runs/47732291272/job/146344217114) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733256182)
