# EDGE-026 Job with retries 0 runs one attempt

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`job_pass` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L455), [`record_attempt` in jobs.rs](../../../../../daemon/src/state/jobs.rs#L474), [`start_run` in admin.rs](../../../../../daemon/src/api/admin.rs#L1352).
- Verification: The job pass compares failed attempt number with retries and handles its timeout branch. Explicit zero and default retry values should yield the same maximum. T6 exercises selected retry and timeout cases. [t6_jobs_crons_events_webhooks.rs](../../../../../daemon/tests/t6_jobs_crons_events_webhooks.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: In 20 seeds, the 30-minute decision offset issued no retry for any of the six create and manual cron cases. All 120 cases ended failed with one attempt, one fake runtime start and one failed event. [Hosted job clock](https://github.com/nabedra/container-apps/actions/runs/47747364191/job/146392145532)
- Outstanding: Execute the live three-machine early-exit case and the treats-zero-as-one runtime control.

## December 7 laptop replay

The fixture uses the locally staged code and its real test entry point. [Source and command](../shared/assets/laptop-scale/provenance.txt)

Zero-retry simulated job and manual cron fixtures produced one failed attempt and one failure event per run. The stage took 186.05 s with a 720 s timeout. [Fixture log](../shared/assets/laptop-scale/job-clock.log)
