# EDGE-009 page_token wins over cursor

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761), [`scan` in mod.rs](../../../../../daemon/src/events/mod.rs#L47).
- Verification: The admin handler parses page_token before cursor. Only the selected cursor reaches the event floor guard; old bare cursors can still fail. T6 exercises a subset of ordered cursor/filter behavior. [t6_jobs_crons_events_webhooks.rs](../../../../../daemon/tests/t6_jobs_crons_events_webhooks.rs). [Hosted daemon core run](https://github.com/nabedra/container-apps/actions/runs/47717957435).
- Performance: N/A. The size of the event sample defines coverage.
- Outstanding: Trim below event 100 on three voters, compare valid token plus each stale/early/future cursor byte for byte, and walk the entire SDK result and negative control.
