# 1.2.3 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `backlog/1.2.2` at `c405ce67`, with `main` at `0348108f` merged |
| Branch | `release/1.2.3` |
| Plan | [plans/1.2.3](../../../../plans/1.2.3/README.md) |
| Rubric frozen | 2026-12-20, before any product code. |

The older records stay frozen where they are. [What 1.2.3 does to them](../README.md) lists the ones this release retires or replaces.

## Records

Six records: [usage_webhook.csv](rubrics/usage_webhook.csv), [network_metering.csv](rubrics/network_metering.csv), [quota.csv](rubrics/quota.csv) and [removal.csv](rubrics/removal.csv).

Each record gets at most two fix attempts. After the second failed attempt it is reported as not passing, with the facts.

Verdicts were set on 2026-12-21. The five test files of this release ran once on GitHub Actions on the last product commit of the release (suite `review-1.2.3`, run 50698293326, `11002614`): 27 lib tests and 19 integration tests passed, none failed. The `standard` suite cannot finish on this code base for reasons older than this release: on the commit before the release (`58d35ba4`) and on the release its test job was cancelled at two hours, with older test files timing out on a route removed in an earlier release.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VUSE-001 | Usage records | use-case | PASS | [Note](evidence/usage_webhook/VUSE-001.md), [first live repeat](evidence/usage_webhook/VUSE-001-live.md), [second live repeat](evidence/usage_webhook/VUSE-001-live-2.md). Every sentence of the pass criteria was observed in the in-process cluster, and the test passes in CI run [50698293326](https://github.com/nabedra/container-apps/actions/runs/50698293326) at `11002614`; the mutant failed the three sums. The first scenario was repeated once on three Docker machines at `2a1cb0b8` on 2026-12-21, and every sentence of it was in bounds: the three sums (`pod_ms` 193789 against 193789 from the event log), the pending pod, the job against `JobRun.usage`, labels, continuity and signatures, and the app's last record before the stop held 3 pods, 1.5 cores and 805306368 bytes in one record. The first repeat, at `bbcfd19c`, had found usage outside a record's own `start` and `end` (12 of 38 records) and `held` 0 while pods were stopping; fix round 4 changed both. In the second repeat 11 of 12 app and job records hold the usage of their own window within 21 ms, and the job's first record, a window of 127 ms, reads 49 ms low (the totals are exact). No record ended while the pods were stopping (the stop took 2.7 s), so `held` during a stop was not seen again on Docker machines; `held` equalled the pods placed at `end` in every record looked at. Two fix rounds used. The second repeat was a third trial on this record, allowed by the owner. |
| VUSE-002 | Delivery | invariant | PASS | [Note](evidence/usage_webhook/VUSE-002.md). Checks (1) to (6) over 10 seeds, the failing and recovered events and `usage.test()` pass in CI run [50698293326](https://github.com/nabedra/container-apps/actions/runs/50698293326) at `11002614`; the mutant failed check (2) at `001dda4b`. The leader is stopped by an in-process node shutdown. The 5 min backoff cap and batches of 100 records were not observed. Three fix rounds touched this record (events, arrival order, series gap and backoff), one more than the cap. |
| VUSE-003 | Backlog | invariant | PASS | [Note](evidence/usage_webhook/VUSE-003.md). The outage, midnight, backup and restore, and removal scenarios pass in CI run [50698293326](https://github.com/nabedra/container-apps/actions/runs/50698293326) at `11002614`; the mutant added a row to `usage_outbox` in every window at `001dda4b`. One fix round (rows of an earlier day) and one correction of the outage test to the record's wording. The day split of volume and machine rows was not observed. |
| VNET-001 | Network bytes | use-case | PASS | [Note](evidence/network_metering/VNET-001.md). Steps (1) to (7) measured inside the bounds once on three Docker machines at `1f412d0f`, with pod traffic crossing the WireGuard overlay; the mutant reported the download of (2) as private bytes. Not repeated after later changes (the settle timing of fix round 4, the `overlay_only` policy chain). The restarted pod got a new address, so a reused address was not exercised. |
| VQUO-001 | Label quotas | invariant | PASS | [Note](evidence/quota/VQUO-001.md), [live repeat](evidence/quota/VQUO-001-live.md). Every step passes in CI run [50698293326](https://github.com/nabedra/container-apps/actions/runs/50698293326) at `11002614`; the first two steps were repeated on three Docker machines at `bbcfd19c`; the mutant ran 6 pods in the first step. The leader is stopped by an in-process node shutdown. |
| VDEL-002 | Removed surfaces | invariant | PASS | [Note](evidence/removal/VDEL-002.md). All eight tests pass in CI run [50698293326](https://github.com/nabedra/container-apps/actions/runs/50698293326) at `11002614`; the mutant failed the name search, the `404` check and the control. State format 4 refuses a 1.2.2 state by the format check; a real 1.2.2 `state.db` was not tried. |
