# EDGE-009 page_token wins over cursor

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761), [`scan` in mod.rs](../../../../../daemon/src/events/mod.rs#L47).
- Verification: The scoped step at 6831e4b passed the corrected 500-event fixture alternating voters. Token continuation gave the same range with a stale or later explicit cursor. Trimming past the issued anchor returned `not_found`. The admin handler applies the retention check to the token-selected position. [Hosted runtime step](https://github.com/nabedra/container-apps/actions/runs/47729432029/job/146335175510) [Hosted model](https://github.com/nabedra/container-apps/actions/runs/47722757004/job/146314104272)
- Performance: N/A. The size of the event sample defines coverage.
- Outstanding: Walk the same retained range through the SDK and run the runtime cursor-first negative control.

## December 7 laptop replay

The fixture uses the locally staged code and its real test entry point. [Source and command](../shared/assets/laptop-scale/provenance.txt)

Continuation tokens overrode explicit cursors on all three voters. A cursor below the trimmed floor received not_found. The stage took 6.41 s with a 180 s timeout. [Fixture log](../shared/assets/laptop-scale/event-ranges.log)
