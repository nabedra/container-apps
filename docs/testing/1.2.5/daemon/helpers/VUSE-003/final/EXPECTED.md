# VUSE-003 on the commit that ships: what is run and what is expected

Fixed before the first run. F = `release/1.2.5` at `982a4fc9`. The record is the row VUSE-003 of
`docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv`.

## The check

The check is the repository's own test file `daemon/tests/v3_usage_backlog.rs`, as it is on F (sha256
`3c6d83f99a41ee204859d4a614357c970bb87b1dbd5e6163f3e51b2eeaf0aa0f`), with the support files on F. One test binary,
`v3_usage_backlog`, three tests:

- `a_receiver_that_is_down_keeps_the_outbox_still_and_widens_the_records`
- `a_settle_that_crosses_midnight_is_split_and_the_earlier_day_is_deleted`
- `a_backup_with_undelivered_batches_restores_empty_and_remove_discards_them`

Command, from `daemon/`: `cargo test --locked --features integration-faults --test v3_usage_backlog -- --nocapture --test-threads=1`.

Control: the patch `docs/testing/1.2.3/daemon/helpers/VUSE-003/cut-record-while-undelivered.patch` (unchanged, sha256
`a64ee435f5d769b7206f63124b908e391114e7c4062056f9f5123ca5174a748e`), then the outage test alone (the filter
`a_receiver_that_is_down`).

## What differs from the committed check

1. The feature `legacy-v1` of the earlier command no longer exists on F: `--features integration-faults` only.
2. It runs on a GitHub runner with plain `cargo`, not on the laptop through `~/nca123/bin/cg` with `nice`.
3. The control's patch is applied with `git apply` (before: the same one-line edit by `sed`).
4. The control's test runs to its own end. Before, it was stopped by hand after failed window 31. It is expected to
   end by its own wait for the recovery (720 s).
5. `run.sh` records the commit, the tree hashes, the binaries' SHA-256, `uptime` and times.

No expectation, bound or count is changed: the test file is not touched.

## Which build is observed

The record names an in-process cluster. What runs is F's source compiled by cargo's test profile (optimised, debug
assertions on, feature `integration-faults`, harness fakes for runtime, network and proxy), not the shipping binary.
The workflow also builds F's shipping binary; its SHA-256 is recorded and nothing of this record is observed in it.

## Readings (those of the committed check)

- "the row count of `usage_days` does not grow" against "An app deployed during the outage ...": the deployed app
  adds its own `usage_days` row. The count is read without that app's rows.
- "from its second failed window to its last": failed windows 2 to 30, the baseline being whatever rows the second one
  holds. The receiver answers `200` again at the 31st failed seal.
- "`nca cluster backup`": the test calls `cluster::backup`, the function `GET /v3/backup` (that command) calls; the
  command line itself is not run. "`cluster.usage.remove()`": the test sends `DELETE /v3/usage-webhook`, which is what
  the SDK call sends; the SDK is not run.
- "its `usage_outbox` and `usage_days` are empty after the restore": both empty right after the restore, before the
  node restarts; once it serves, the outbox is empty and any `usage_days` row is newer than the restore and of no app
  of the earlier cluster (the restored cluster has begun to meter).

## Expected

The check: the three tests `ok`, exit status 0, no line starting `FAIL`. Sentence by sentence:

| # | Sentence of the pass criteria | Observed true when |
|---|---|---|
| 1 | 3 voters, 3 workers, `every` 10 s, 8 apps of one pod | the outage test's set-up lines show 8 apps of one pod and `every` 10000 ms |
| 2 | `200` for 3 windows, `503` for 30, then `200` | the receiver's answers: three seals answered `200`, then `503` to the 31st failed seal, then `200` |
| 3 | the rows of `usage_outbox` are the same rows | each of 3 controllers: at least 29 samples, 0 different |
| 4 | the row count of `usage_days` does not grow | each controller: 0 samples outside the base |
| 5 | a new app is sent in a new batch and adds one row | each controller: one added row, a new `seq`, holding `ob-late` |
| 6 | one record per app covering the outage, at least 29 windows | 8 `OK` lines, one per app, `end - start` >= 290000 ms |
| 7 | sums equal the oracle within 25 ms per pod interval | every sum line `OK` (9 apps, 3 quantities), one body per id |
| 8 | pod records on both sides of midnight sum within 25 ms | the midnight test's sum lines `OK` for `mid-a` and `mid-b` |
| 9 | no `usage_days` row of the earlier day after acknowledgement and settle | rows of the earlier day `[0, 0, 0]` while the pods still run |
| 10 | the restored cluster sends neither batch | two undelivered at the backup; neither id nor body is received again |
| 11 | `usage_outbox` and `usage_days` empty after the restore | 0 and 0 right after the restore (reading above) |
| 12 | its first batch has an id never sent before | the line `OK` |
| 13 | `remove()` empties `usage_outbox` and nothing more is sent | 0 rows on 3 controllers, 0 requests in 45 s |
| 14 | control: rows are added to `usage_outbox` in every window, and it fails | the outage test `FAILED` with "the rows of usage_outbox changed", and on each controller the row count of window `n + 1` is above that of window `n` for n = 1 to 30 |

Not part of the pass criteria and not judged: the day split of volume and machine rows, the SDK, the `nca` command
line, Docker machines.
