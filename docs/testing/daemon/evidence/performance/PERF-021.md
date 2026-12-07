# PERF-021 — Cron firing delay with twenty crons

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: The cron sweep records due instances then jobs schedule their first attempts; runtime clocks and replay affects actual start timing. [jobs/mod.rs](../../../../../daemon/src/jobs/mod.rs)
- Verification: FT-031 established bounded recording in the simulators; live step 8 sees one real cron fire. Neither gives twenty aligned simultaneous runtime start times. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680)
- Performance: Scheduled-to-start p50≤2 s/p99≤4 s, none early, p99 ≤k3s.
- Outstanding: Twenty aligned minute crons for ten measured mins per product, exactly 200 first-attempt timestamps and matching k3s CronJobs.
