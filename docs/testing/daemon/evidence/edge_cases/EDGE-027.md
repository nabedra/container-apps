# EDGE-027 Job without timeout is never stopped

**Full rubric status** UNVERIFIED

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`job_pass` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L455), [`stop_pass` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L647), [`record_attempt` in jobs.rs](../../../../../daemon/src/state/jobs.rs#L474).
- Verification: A job attempt's timeout check is conditional on a configured timeout. The stop loop has separate cancellation and placement causes. T6 includes selected jobs with and without timeout. [t6_jobs_crons_events_webhooks.rs](../../../../../daemon/tests/t6_jobs_crons_events_webhooks.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: In all 20 seeds the 72-hour production-decision offset issued no timeout. The fake runtime recorded no stop before the fixture released the process and it completed once. The ten-minute default control triggered the expected timeout assertion. [Hosted fixed and control results](https://github.com/nabedra/container-apps/actions/runs/47747364191/job/146392145532)
- Outstanding: Observe the prescribed 48-hour simulated process lifetime through exit and a real 20-minute container trace across three machines.

## December 7 laptop replay

The fixture uses the locally staged code and its real test entry point. [Source and command](../shared/assets/laptop-scale/provenance.txt)

Advancing the logical clock 72 hours did not introduce a default timeout, and the fake job later exited successfully. The stage took 186.05 s with a 720 s timeout. [Fixture log](../shared/assets/laptop-scale/job-clock.log)
