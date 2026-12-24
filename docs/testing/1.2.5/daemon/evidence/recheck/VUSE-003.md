# VUSE-003 on the commit that ships: in-process cluster on a GitHub runner

No verdict is set here. This is the record of 1.2.3 (`docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv`), run once
with its control on 2026-12-23. The earlier evidence is in
[1.2.3](../../../../1.2.3/daemon/evidence/usage_webhook/VUSE-003.md) and is not edited. Expectations and readings were
committed before the first run: [EXPECTED.md](../../helpers/VUSE-003/final/EXPECTED.md).

## Readings and changes to the committed check

Readings (those of the committed check; the orchestrator decides them):

- "the row count of `usage_days` does not grow" against "An app deployed during the outage is sent in a new batch": the
  deployed app necessarily adds its own `usage_days` row. The count is read without that app's rows. With them it went
  from 14 to 15.
- "`nca cluster backup`" is the function that command ends in (`cluster::backup`), and "`cluster.usage.remove()`" is
  its request (`DELETE /v3/usage-webhook`). Neither the command line nor the SDK was run.
- "In-process cluster": F's source compiled by cargo's test profile with `integration-faults` and fake runtime, network
  and proxy. Nothing was observed in the shipping binary.

Changes: the feature `legacy-v1` no longer exists, so only `integration-faults`; plain `cargo` on a runner; the
control's patch applied with `git apply`; the control's test ran to its own end (before: stopped by hand after failed
window 31). The test file, the patch, the bounds and the counts are unchanged.

## What ran

- Product: the trees `daemon`, `sdk`, `scripts` and `aws-handler` of the built commit `a15e35c8` equal those of F
  (`982a4fc9`), checked inside each job. Ubuntu 26.04.1, 4 CPUs.
- The shipping binary each job built: `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`,
  38,835,608 bytes, `nca 1.2.5`.
- Test binary `v3_usage_backlog` (`daemon/tests/v3_usage_backlog.rs`):
  `cargo test --locked --features integration-faults --test v3_usage_backlog -- ...`.

| | Check | Control |
|---|---|---|
| Run | [51311104460](https://github.com/nabedra/container-apps/actions/runs/51311104460) | [51311210689](https://github.com/nabedra/container-apps/actions/runs/51311210689) |
| Arguments | `--nocapture --test-threads=1` | patch applied, `--nocapture a_receiver_that_is_down` |
| Test binary SHA-256 | `55bd836bcb2c13cfda1b31c6787ed503c3dc598f62b8714b57ae66bb5f8a5d8b` | `197ad0f3a1c9eba48c8cf136b6ac7ba72b73fc216ff0f26617d9fddd8917da08` |
| Test start and end (UTC) | 10:54:05 to 11:09:42 | 11:03:12 to 11:20:42 |
| Load average at start, at end | 4.82, 0.28 | 5.69, 0.60 |
| Result | 3 passed, 0 failed, 937 s; 119 `OK`, 0 `FAIL` | 0 passed, 1 failed, 1050 s; 4 `OK`, 18 `FAIL` |

Tests that ran in the check, all `ok`:

- `a_receiver_that_is_down_keeps_the_outbox_still_and_widens_the_records`
- `a_settle_that_crosses_midnight_is_split_and_the_earlier_day_is_deleted`
- `a_backup_with_undelivered_batches_restores_empty_and_remove_discards_them`

## Pass criteria, sentence by sentence

| # | Sentence | Observed |
|---|---|---|
| 1 | In-process cluster of 3 voters and 3 workers, `every` 10 s, 8 apps of one pod each | True. `ob-0` to `ob-7`, one pod each, `every` 10000 ms. |
| 2 | The receiver answers `200` for 3 windows, `503` for 30 windows, then `200` | True. A window is a seal; the first is short (the apps' first record ends 84 ms after the deploy). Batches `.1.1` to `.1.3` got `200`, from `.1.4` on `503`, until the 31st failed seal, 300,709 ms after the first failed answer; then `200`. At that moment `undelivered` 2, `last_error` `503 Service Unavailable`. |
| 3 | From its second failed window to its last the rows of `usage_outbox` are the same rows | True. On each of 3 controllers 577 samples, 0 different. Base `4:4373:d5f3978a6b8719f9` (seq, bytes, SHA-256 prefix). Windows 2 to 30, 29 distinct. |
| 4 | and the row count of `usage_days` does not grow | True, under the reading above. 14 rows on each controller, 0 samples outside the base; 15 from window 16 with the late app's one row. |
| 5 | An app deployed during the outage is sent in a new batch and adds one row | True. `ob-late` deployed in failed window 15; each controller gained `5:527:73ae99fb85db1fe3`, batch `.1.5` holding only `ob-late`. |
| 6 | Each of the 8 apps gets exactly one record that covers the outage, `end - start` at least 29 windows | True. For each app one record of 520,000 ms (52 windows), from 23,364 to 543,364 ms after the deploy; its start is the end of that app's undelivered record in `.1.4`. It is that long because the delivery backoff had grown: the backlog was acknowledged 219.6 s after the receiver answered `200` again. |
| 7 | after deduplicating on `id` every quantity sums to the oracle within 25 ms per pod interval | True. 36 requests, 19 distinct batches, 83 records, one body per id. All 9 apps: `pod_ms` and memory differ by 0, CPU by at most 0.8 core ms (allowed 6.2 to 15). Records are continuous; none holds a zero. |
| 8 | With 00:00 UTC inside a run, a pod's records on both sides sum to its interval within 25 ms | True. `mid-a` `pod_ms` 226,133 against 226,133, `mid-b` 226,142 against 226,142; CPU -0.5, memory 0. In the `usage_days` rows 166,653 ms before and 20,001 ms after 00:00 on each controller. One record of each app straddles 00:00 (-11,379 to +58,619 ms): records are cut at settles, the split is in the rows. |
| 9 | once the records that end after midnight are acknowledged and every machine has settled past midnight no controller holds a row of the earlier day | True, with the pods still running. Rows of the earlier day `[2, 2, 2]` at +28.7 s, `[0, 0, 0]` at +59.4 s; nothing undelivered from +53.9 s; 1 batch held a record ending after midnight, acknowledged; every worker's settle 50,002 ms past midnight; the later day's rows still there. |
| 10 | a backup taken while two batches are undelivered, restored: the restored cluster sends neither | True. Backup of 938,048 bytes holding outbox seqs [3, 4] and 9 `usage_days` rows. The restored cluster sent 4 requests, batches `.2.5` to `.2.8`; neither old id nor old body. |
| 11 | its `usage_outbox` and `usage_days` are empty after the restore | True right after the restore, before the node restarted: 0 and 0. Once serving (48 ms): outbox 0 and one `usage_days` row, of the machine `0000000000000007`, written 98 ms after the restore began by the restored cluster's first seal. No row of the backup's apps; none of its 20 records starts before the restore. |
| 12 | the first batch it sends has an `id` the earlier cluster never sent | True. `.2.5`, 1.654 s after the restore; none of its 4 ids is among the 4 heard before. |
| 13 | `cluster.usage.remove()` with undelivered batches leaves `usage_outbox` empty and nothing more is sent | True. 2 undelivered, `removed: true`; outbox, `usage_days`, `usage_key`, `usage_webhook` 0 rows on 3 controllers; a `GET` answers not found; 0 requests in the 45 s after the first 3 s. |
| 14 | Negative control: a build that cuts a new record for an undelivered resource adds rows in every window and fails | True, see below. |

## Negative control

The committed patch applies to F unchanged ([applied.diff](assets/VUSE-003/final/control/applied.diff)). On each of
3 controllers `usage_outbox` held n rows in failed window n for n = 1 to 31, so a row was added in every window
([windows.txt](assets/VUSE-003/final/control/windows.txt)). First `FAIL` in window 3, "the rows of usage_outbox
changed"; 556 of 576 samples per controller differed. The test then ended `FAILED` by its own limit: "timed out after
720s waiting for: the backlog delivered and every app's wide record received".

## Differences from the earlier check

No sentence differs. Numbers: each app now has a first record of 84 ms and a second of 3,281 ms where the earlier run
had one of 2,879 ms; the earlier day's rows went at +59.4 s (before: +57.8 s); the restored cluster sent 4 batches
(before: 5).

## Not covered

- The day split of volume and machine rows: the offset clock moves only the workers' attribution.
- The command line, the SDK, Docker machines and the shipping binary.
- "the parts sum to the interval exactly" (specification, not in the pass criteria): `pod_ms` and memory did; CPU was
  0.5 to 1.0 core ms below the oracle (whole numbers in the rows, a fraction in the oracle).
- Both logs hold `openraft` "failed to send a heartbeat" warnings (312 and 118) and no other warning, no error.

## Run it again

```
gh workflow run record.yml --ref <branch> -f record=VUSE-003 -f ref=<branch> \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-003/final/run.sh check "$RECORD_OUT"'
```

and with `control` in place of `check`. Raw results: [assets/VUSE-003/final](assets/VUSE-003/final/).
