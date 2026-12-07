# EDGE-028 Calendar edge schedules fire exactly once

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`parse_schedule` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L37), [`next_after` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L129), [`latest_at_or_before` in mod.rs](../../../../../daemon/src/jobs/mod.rs#L140).
- Verification: Schedule evaluation delegates occurrence enumeration to cron and datetime conversion to chrono-tz. The group must directly cover skipped local times and duplicate fall-back times. Existing tests do not establish the exact calendar instants. [t6_jobs_crons_events_webhooks.rs](../../../../../daemon/tests/t6_jobs_crons_events_webhooks.rs), [cron_failure_replay.rs](../../../../../daemon/tests/cron_failure_replay.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: No 180-minute cadence and DST/leap-day timeline for the specified zones and dates.
- Outstanding: Run 20 fake-clock seeds for leap day and both DST shifts in both zones, record the exact UTC instants and run ten every-minute occurrences live.
