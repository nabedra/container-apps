# PERF-021 — Cron firing delay with twenty crons

[Rubric](../../rubrics/performance.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: The cron sweep records due instances then jobs schedule their first attempts; runtime clocks and replay affects actual start timing. [jobs/mod.rs](../../../../../daemon/src/jobs/mod.rs)
- Verification: FT-031 established bounded recording in the simulators; live step 8 sees one real cron fire. Neither gives twenty aligned simultaneous runtime start times. [Live baseline at d24d577](https://github.com/nabedra/container-apps/actions/runs/47717958660/job/146298621680) Laptop follow-up: One real committed minute occurrence started once after its scheduled instant and exited zero without a pull. The prescribed 200-sample and paired comparator windows remain open. [Measured trace](../laptop-followup/assets/PERF-021-direct-2026-12-07T105923.212-0000.json)
- Performance: Scheduled-to-start p50≤2 s/p99≤4 s, none early, p99 ≤k3s.
- The second fixture completed 20×10 aligned UTC occurrences with one successful attempt each. Min/p50/p99/max were 1.566009/3.804270/5.914705/6.047035 s. Both latency percentiles missed their ceilings and all starts followed the scheduled time. The runtime recorded 15 pulls, so this is a pull-path diagnostic. [Hosted cron samples](https://github.com/nabedra/container-apps/actions/runs/47733256182/job/146347279952)
- Outstanding: The first matching 200-occurrence timeline included pulls. A cached-only series and pinned k3s CronJob comparison remain open.
- A hosted real-runtime test joins 10 UTC minute batches for 20 schedules with each container's inspected start and successful single exit. The first fixture did not reach Ready in its BusyBox cache warm-up and produced no cron times. The corrected fixture starts an explicit SIGTERM-aware warm-up process. [First attempt](https://github.com/nabedra/container-apps/actions/runs/47732291272/job/146344217114) · [Recheck](https://github.com/nabedra/container-apps/actions/runs/47733256182)
- The k3s-only companion obtained exactly 200 successful first attempts across 20×10 UTC CronJob occurrences using the controller’s scheduled timestamp and `crictl inspect` start nanos, with cached images and `Never` pull policy. Min/p50/p99/max were 1.246449/2.431267/3.297204/3.319811 s and none started early. The existing nca series had recorded pulls, so the paired criterion remains open. [K3s runtime samples](https://github.com/nabedra/container-apps/actions/runs/47742927802/job/146378082983) [Scheduled timestamp field](https://v1-33.docs.kubernetes.io/docs/reference/labels-annotations-taints/#batch-kubernetes-io-cronjob-scheduled-timestamp)
