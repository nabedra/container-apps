# VUSE-002 on the commit that ships: every record delivered at least once and counted once

No verdict is set here. Expectations: [EXPECTED.md](../../helpers/VUSE-002/final/EXPECTED.md), committed (`02a106b6`) before
the first dispatch. Script: [run.sh](../../helpers/VUSE-002/final/run.sh).

## What ran

- The record's check is the repository test binary `v3_usage_delivery` (`daemon/tests/v3_usage_delivery.rs`, support
  `daemon/tests/support/usage_receiver.rs`). It ran on GitHub runners through `record.yml`, at `02a106b6`: `982a4fc9` (F) with
  no difference in `daemon`, `sdk`, `scripts` or `aws-handler`. Ubuntu 26.04.1, 4 CPUs, 15983 MiB, rustc 1.94.1, Python 3.14.4.
- Command: `cargo test --locked --features integration-faults --test v3_usage_delivery -- --nocapture --test-threads=1`.
- Tests run: `at_most_16_batches_in_flight`, `delivery_at_least_once_counted_once_over_ten_seeds`,
  `failing_and_recovered_events_and_usage_test`.
- Check: [run 51311218685](https://github.com/nabedra/container-apps/actions/runs/51311218685). `3 passed; 0 failed` in
  1142.69 s; 257 `OK` lines, 0 `FAIL` lines, as expected. Test binary
  `target/debug/deps/v3_usage_delivery-d76094865a3a2004`, SHA-256
  `714ae30c8a9d3154a9f02f775a530f897eaa3be61bb7dc26458eaccbdece9502`. Load 5.14 at the start (after the build), 0.88 at the end.
- Control: [run 51311250807](https://github.com/nabedra/container-apps/actions/runs/51311250807).
- The workflow also built the release binary of the checkout: 38,835,608 bytes, SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the shipping binary. **This check does not run it**: the
  test links F's library into one process (test profile), with fake runtime, network and proxy.

Changes to the committed check: no `legacy-v1` feature (F has none), `--test-threads=1` as the CI job has it, a runner
instead of the laptop. No line of the test, the support file or the control patch changed.

## Sentences of the pass criteria

| Sentence | Observed |
|---|---|
| 3 voters, 3 workers, real clock, `every` 10 s, batch of 5 by configuration, 10 seeds | As set up; seeds 1 to 10 ran, each with 0 false observations. |
| 12 apps over 3 values of `account` and one without, `split_by` `account` | As set up (13 apps of 3 pods); `split` values seen: null, `a`, `b`, `c`. |
| Receiver answers `200`, `500` or closes; 30 % fail; keeps every body | True. The schedule failed 29.4 to 31.0 % of each seed's requests; `500` 15 to 26 and closed 10 to 25 per seed; every answer as scheduled. |
| Leader killed twice per seed, once with requests in flight | True. Another node led after each kill (935 to 1184 ms). In flight just before the first kill: 11, 11, 11, 1, 11, 4, 1, 2, 1, 1 (seeds 1 to 10). |
| (1) every `id` received, bodies under one `id` identical | True: no seq missing from 1 to the last (80 to 92 ids), no id with two bodies over 35 to 62 repeated deliveries, every signature verifies. |
| (2) every quantity sums to the oracle within 25 ms per pod interval | True: 39 of 39 sums in every seed, over the `2xx` bodies and over all bodies. `pod_ms` in records equals the event log exactly in all 10 seeds; largest difference of any sum 2.2 (allowed 18.8 for that one). 33 to 37 machine records per seed exact and continuous. |
| (3) at most 5 records, one `account` per batch, unlabelled only in `split` null | True in every seed; most records in a batch 5. |
| (4) each record's `start` equals the `end` of the one before, in order of arrival | True: 0 violations in all 10 seeds (per series, see EXPECTED.md). The first note of 2026-12-20 had it false in 3 seeds. |
| (5) at least 20 retried deliveries and 2 leader changes | True: 35 to 62 retried, 2 changes per seed. |
| (6) 0 undelivered at the end; a last error while failing | True: 0, no oldest, no last error at the end; 120 to 245 readings per seed with a last error (`500 Internal Server Error`; `the connection ended before an answer came (connection error)`). |
| Failing past the threshold: `delivery_failing` once, `delivery_recovered` once after the next `200` | True, threshold 15 s: one `usage.delivery_failing` 15,094 ms after `data.since`; the first `200` came 18.7 s after the receiver recovered, one `usage.delivery_recovered` about 0.2 s after it; still one of each 25 s later. |
| `usage.test()` delivers one batch with no records that verifies | True: one request, `records` `[]`, `split` null, verifies in Rust and with `webhook.verify_usage` (exit 0). |
| Negative control fails (2) | True, below. |

## Per seed

| seed | requests | ids | retried | answered `500` / closed / sender killed | `pod_ms`, records = event log | readings with a last error |
|---|---|---|---|---|---|---|
| 1 | 126 | 81 | 45 | 17 / 17 / 11 | 2382299 | 195 of 456 |
| 2 | 145 | 92 | 53 | 24 / 17 / 12 | 2368270 | 141 of 434 |
| 3 | 140 | 90 | 50 | 15 / 22 / 13 | 2378537 | 156 of 386 |
| 4 | 133 | 92 | 41 | 15 / 25 / 1 | 2365617 | 155 of 453 |
| 5 | 135 | 85 | 50 | 21 / 16 / 12 | 2375611 | 153 of 436 |
| 6 | 136 | 92 | 44 | 18 / 22 / 4 | 2376237 | 120 of 394 |
| 7 | 153 | 91 | 62 | 19 / 24 / 12 | 2373319 | 182 of 402 |
| 8 | 115 | 80 | 35 | 23 / 10 / 2 | 2375846 | 245 of 416 |
| 9 | 140 | 83 | 57 | 20 / 20 / 10 | 2356095 | 160 of 408 |
| 10 | 143 | 92 | 51 | 26 / 16 / 6 | 2373232 | 181 of 409 |

## Beside the pass criteria

- 16 batches in flight: 84 requests of one record each, never more than 16 at once, and 16 reached.
- Backoff, seeded scenario: before the second attempt 1004 to 1406 ms (242 cases), before the third 2005 to 2395 ms (71
  cases), longest wait seen 16.1 s. No wait under 1 s in any seed (the first note had 15 to 26 per seed).

## Control

[delete-on-send.patch](../../../../1.2.3/daemon/helpers/VUSE-002/delete-on-send.patch) applied to F unchanged (one added line in
`daemon/src/usage/deliver.rs`, [as applied](assets/VUSE-002/final/control-applied.diff)), seed 1. The test failed
(`0 passed; 1 failed`, 327 s) with 4 false observations: (2) over the `2xx` bodies 0 of 39 sums (`pod_ms` 6328946 against
9383638, still 3054692 short 45 s later); (2) gaps in the machine records; (5) 0 retried deliveries (280 requests, 280 ids, 92
failed); (6) no last error in 0 of 1245 readings. (1), (3), (4) and (2) over every body read held, as on 2026-12-20.

## The log

The check's log is 58 MB, nearly all warnings of `openraft` and the daemon. The seeded test does not shut a seed's nodes down
(`Cluster`'s `Drop`, `daemon/tests/support/cluster.rs:179`, aborts only the forwarding tasks), so later seeds run beside the
earlier clusters, which have lost their links: warnings per seed grow from 34 (seed 1) to 42,521 (seed 10), and from seed 2 on
`cannot bind the wake listener` (`127.0.0.1:2054`, 915 lines) appears. The events test, in its own runtime, has none. This is
the committed harness, not one daemon per machine; no sentence was affected.

## Not covered

The shipping binary and real machines; a crash of the process (a kill is `Node::shutdown`); the default batch of 100 records;
a `2xx` other than `200`; the 5 min cap of the backoff and the default 5 min failing threshold; `split` null without
`split_by`; the SDK's `verify_usage` on the seeded bodies (only on the test batch); `cluster.usage.get()` and `test()` through
the Python object.

## Files and rerun

Under [assets/VUSE-002/final/](assets/VUSE-002/final/): `check-results.txt` (every `OK`, `FAIL`, `OBS` and seed line),
`check.log.gz` (the whole log), `check-run.txt`, `control.log.gz`, `control-run.txt`, `control-applied.diff`.

```
gh workflow run record.yml --ref final/VUSE-002 -f record=VUSE-002 -f ref=final/VUSE-002 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-002/final/run.sh check "$RECORD_OUT"'
```

The control is the same with `control` in place of `check`.
