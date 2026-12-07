# EDGE-009 page_token wins over cursor

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761), [`scan` in mod.rs](../../../../../daemon/src/events/mod.rs#L47).
- Verification: The admin handler parses the page token before the explicit cursor and checks the chosen position against the retained floor. The hosted regression plants 500 dense events, alternates voters, compares every stale or later explicit cursor with token alone, then trims past an issued anchor and checks for `not_found`. [Hosted runtime checks](https://github.com/nabedra/container-apps/actions/runs/47725034778) [Hosted model](https://github.com/nabedra/container-apps/actions/runs/47722757004/job/146314104272)
- Performance: N/A. The size of the event sample defines coverage.
- Outstanding: Read the hosted runtime results, walk the same retained range through the SDK and run the runtime cursor-first negative control.
