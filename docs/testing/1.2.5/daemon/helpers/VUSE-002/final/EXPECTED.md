# VUSE-002 on the commit that ships: expectations, fixed before the first run

The record is the row `VUSE-002` of [usage_webhook.csv](../../../../../1.2.3/daemon/rubrics/usage_webhook.csv). Its check is
the repository's test binary `v3_usage_delivery` (`daemon/tests/v3_usage_delivery.rs`, support file
`daemon/tests/support/usage_receiver.rs`), as `docs/testing/1.2.3/daemon/evidence/usage_webhook/VUSE-002.md` describes it, with
the control `docs/testing/1.2.3/daemon/helpers/VUSE-002/delete-on-send.patch`. Product under test: `982a4fc9` (F). The
test links the library of F into one process (test profile); it does not run the shipping binary.

## Changes to the committed check

- Features: `integration-faults` only. The first note also named `legacy-v1`, which F's `daemon/Cargo.toml` no longer has.
- `--test-threads=1`, as the later committed run of this check has it (CI job `review-1-2-3`); the test holds a semaphore of
  one anyway.
- Where it runs: a GitHub runner through `record.yml`, not the laptop.
- No line of the test, the support file or the patch is changed. No bound or count is changed.

## What is run, once

1. Check: all three tests of the binary: `delivery_at_least_once_counted_once_over_ten_seeds`,
   `failing_and_recovered_events_and_usage_test`, `at_most_16_batches_in_flight`.
2. Control, in its own dispatch: the patch applied, `VUSE002_SEEDS=1`, the seeded test only.

## Expected of the check

`3 passed; 0 failed`, no line starting `FAIL`, and 257 lines starting `OK`: 24 per seed for 10 seeds, 14 in the events test,
3 in the in-flight test. Sentence by sentence, each in every seed:

| Sentence of the pass criteria | Observed by, and the bound |
|---|---|
| 3 voters and 3 workers, real clock, `every` 10 s, batch of 5 by configuration, 10 seeds | seeds 1 to 10, `EVERY_MS` 10000, `usage_batch_records` 5 |
| 12 apps over 3 values of `account` and one without, `split_by` `account` | 13 apps of 3 pods, 4 each of `a`, `b`, `c` |
| receiver answers `200`, `500` or closes; 30 % fail; keeps every body | schedule fails 3 of every 10 arrivals; share 25 to 35 %; both kinds above 0; every answer as scheduled |
| leader killed twice per seed, once with requests in flight | 2 kills, each replaced by another node; at least 1 request in flight at the receiver before the first |
| (1) | every seq from first to last received, one cluster, one series; all bodies under one id identical; signatures verify |
| (2) | each of the 39 sums within 25 ms per pod interval (3 intervals per app), over the 2xx-answered bodies and over all bodies; machine records exact and continuous |
| (3) | at most 5 records, one value of `account`, `split` names it, unlabelled only where `split` is null |
| (4) | each record's `start` equals the `end` of the one before, in order of arrival: 0 violations |
| (5) | at least 20 retried deliveries and 2 leader changes |
| (6) | 0 undelivered at the end with no last error; a last error read while the receiver failed |
| failing longer than the threshold: `delivery_failing` once, `delivery_recovered` once after the next `200` | threshold 15 s by configuration; exactly one of each, also 25 s after recovery |
| `usage.test()` delivers one batch with no records that verifies | exactly one test request, no records, verifies in Rust and with the SDK's `webhook.verify_usage` |

Not a sentence of the pass criteria, run by the same binary and reported: at most, and as many as, 16 requests in flight.

## Expected of the control

The seeded test fails for seed 1, with a line `FAIL [seed 1] (2) over the acknowledged (2xx) bodies`.

## Readings (both texts)

- (4) says "for each resource, in order of arrival, each record's `start` equals the `end` of the one before". VUSE-001 says
  "A record is one resource (...) under one set of `labels` and `machine_labels`". The workers of this scenario carry three
  machine labels, so one app has up to three records per window, which cannot follow one another. Read per series
  (`kind`, `resource_id`, `machine_labels`), as the committed test and the first note read it.
- (1) "every `id` was received at least once": the receiver cannot know an id the cluster never sent, so it is read as no seq
  missing between the first and the last, with 0 undelivered at the end.
- `cluster.usage.get()` and `cluster.usage.test()` are observed as the routes F's SDK calls for them
  (`sdk/python/src/nabedra_container_apps/_usage.py`: `GET /v3/usage-webhook`, `POST /v3/usage-webhook:test`), not through
  the Python object.

F groups usage reports in a burst (PR #659). That changes when a report is sent, not what a sentence observes: the bounds
above and the test's 32 s wait after the last stop stand.
