# VUSE-002 Every record is delivered at least once and counted once: in-process observations

This note records what was observed in the in-process cluster. No verdict is set here. One sentence of the pass criteria, (4), was false in some seeds of every run of the seeded test (see "Finding").

## What was run

- Base commit: `001dda4b` (`origin/release/1.2.3`, merge of PR #440). Branch `t/vuse-002`. The tests, the mutant patch and the logs are in commit `2d7ea9a3`; a second commit on top of it carries a one-word fix to a printed label and this note. Product code (`daemon/src`) is unchanged in every tree that was committed; the negative control changed one line of it for one run and was reverted with `git checkout -- daemon/src`.
- Date: 2026-12-20 (UTC). Machine: WSL Ubuntu, rustc 1.94.1; another run was using the machine at the same time.
- Support file: `daemon/tests/support/usage_receiver.rs`, used as it is; nothing was added to it. Test file: `daemon/tests/v3_usage_delivery.rs`, three tests, run one at a time (a semaphore of one).
- Cluster of every test: 3 controllers (the three Raft voters, size 0) and 3 workers of 16 cores / 32 GiB, 16 cores / 24 GiB and 8 cores / 16 GiB, started in process; runtime, network and proxy are the harness's fakes; the real clock runs; the receiver is an HTTPS server in the test process with a certificate the daemons trust. All calls are HTTP calls to the leader's API over its Unix socket (`GET /v3/usage-webhook` is what `usage.get()` maps to, `POST /v3/usage-webhook:test` what `usage.test()` maps to).
- Commands (from `daemon/`, each through `nice -n 19 ~/nca123/bin/cg`):
  - `cg test --locked --features integration-faults,legacy-v1 --test v3_usage_delivery --no-run`: `Finished`, exit 0 ([cg-build-no-run.txt](assets/VUSE-002/cg-build-no-run.txt), taken on the final tree).
  - `cg fmt --all -- --check`: exit 0 ([cg-fmt-check.txt](assets/VUSE-002/cg-fmt-check.txt)).
  - Run 1, 19:52 to 20:13: `cg test --locked --features integration-faults,legacy-v1 --test v3_usage_delivery -- --nocapture` (all three tests). `failing_and_recovered_events_and_usage_test` ok, `at_most_16_batches_in_flight` ok, `delivery_at_least_once_counted_once_over_ten_seeds` FAILED after 1102.8 s in all: 3 seeds with (4) false (2, 3, 5), 5 seeds with a check of mine that was wrong (2, 7, 8, 9, 10; below) ([run 1](assets/VUSE-002/run-1-all-three-tests.txt)).
  - Run 2, 20:15 to 20:30: the same with the filter `delivery_at_least_once_counted_once_over_ten_seeds`, after I corrected two checks of my own test code: the share of failed requests counted requests that were never answered because the leader that sent them was killed as failures (now: every answered request got what the seed's schedule says, and the schedule fails 25 to 35 % of the requests), and a check that a repeat comes 1 s after a failed attempt, which the record does not ask for and which did not allow for a batch that an acknowledgement of another batch wakes (now an observation). FAILED after 878.4 s: seeds 2, 4, 6 and 8 with (4) false and seeds 4 and 6 with (2) false ([run 2](assets/VUSE-002/run-2-seeds-test-after-correcting-two-checks.txt)).
  - Run 3, 20:33 to 20:52: the same filter, after I made the wait for quiescence longer (see "Quiescence") and added observations that run when (2) fails. FAILED after 1066.6 s: 237 observations true, 3 false, all three are (4) in seeds 3, 6 and 10 ([run 3](assets/VUSE-002/run-3-seeds-test-final.txt)). All the numbers below are from run 3 unless a run is named. The test file of run 3 differs from the committed one in two lines: `VUSE002_SEEDS` (an environment variable that selects seeds, unset means the record's ten; it was added for the negative control) and a printed label ("of 117 sums" read "of 39 sums": 13 apps times 3 sums; it was wrong in every log).
  - Negative control, 20:55 to 21:03: `VUSE002_SEEDS=1 cg test ... --test v3_usage_delivery -- --nocapture delivery_at_least_once_counted_once_over_ten_seeds` on the tree with [delete-on-send.patch](../../helpers/VUSE-002/delete-on-send.patch) applied (see below) ([log](assets/VUSE-002/negative-control-run.txt)).

## The scenario

- `UsageWebhook` with `every` 10 s and `split_by` `account`; node setting `usage_batch_records` 5; `usage_failing_after` and `usage_parallel` at their defaults in the seeded test (5 min, 16). The three workers carry three different machine labels, `rack=r3`, `rack=r4` and `rack=r5`, so that an app has up to three records per window. The record does not say anything about machine labels: this is my choice, made to get more than 5 records per `account` value in a window. The records of one resource are then in up to three series (kind, resource id, machine labels), and the continuity of (4) is read per series, as the support file's `continuity_problems` does.
- Apps: 12 apps `d-a1` to `d-a4`, `d-b1` to `d-b4`, `d-c1` to `d-c4` with labels `account=a|b|c` and `env=prod`, and `d-none` with `env=prod` only (my reading of "12 apps over 3 values of the label `account` and one app without it": 12 labelled, 13 in all). Each has 3 pods of 0.25 core and 64Mi. The webhook and the apps are deployed in one batch.
- Receiver: answers each request after 100 to 599 ms (drawn from the seed and the request's arrival number). The schedule is a function of the seed and the request's arrival number: in each block of 10 consecutive requests exactly 3 fail, at positions the seed draws, each answered `500` or read and closed unanswered with probability one half; the others answer `200`. The kill times are drawn from the seed. The arrival numbers themselves depend on timing, so a rerun with the same seed repeats the schedule per request number, not the exact order of events.
- Kills: the first at 14 to 20 s after the deploy, while a request is in flight (the receiver holds the next request 2.5 s and the kill follows its arrival; the daemons give a receiver 3 s); the second 4 to 13 s after the node killed first is serving again. A kill is the harness's `Node::shutdown` of the leader, and the killed node is started again each time. The run goes on until at least 60 s after the deploy and 20 retried deliveries; then every app is stopped.
- Quiescence: every pod has `pod.stopped`, a record that ends at least 32 s after the last stop was received, and `usage.get()` says 0 undelivered. (Run 1 and run 2 used 12 s; see below.)
- Oracle: VUSE-001's (`pod.scheduled` to `pod.stopped` per pod from the event log, 250 millicores and 64 MiB per pod).

## Per seed (run 3)

Counts at the receiver. `retried` is requests minus distinct batch ids. `killed` is requests the receiver read and never decided on because the daemon that sent them was killed (their connection was dropped).

| seed | requests | distinct ids (seq 1 to) | retried | answered 200 | answered 500 | closed unanswered | killed | leaders seen | records | batches of 5 | most in flight |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 113 | 71 | 42 | 71 | 16 | 15 | 11 | 0,2,0 | 267 | 42 | 12 |
| 2 | 117 | 71 | 46 | 72 | 19 | 12 | 14 | 0,2,1 | 267 | 42 | 12 |
| 3 | 115 | 70 | 45 | 72 | 14 | 16 | 13 | 0,2,0 | 267 | 39 | 12 |
| 4 | 86 | 61 | 25 | 61 | 10 | 14 | 1 | 0,1,0 | 228 | 35 | 11 |
| 5 | 114 | 71 | 43 | 71 | 17 | 14 | 12 | 0,2,1 | 267 | 42 | 12 |
| 6 | 113 | 71 | 42 | 71 | 12 | 18 | 12 | 0,1,0 | 267 | 39 | 12 |
| 7 | 100 | 61 | 39 | 61 | 14 | 14 | 11 | 0,1,0 | 228 | 35 | 12 |
| 8 | 100 | 61 | 39 | 61 | 19 | 9 | 11 | 0,2,1 | 228 | 35 | 12 |
| 9 | 111 | 71 | 40 | 71 | 15 | 14 | 11 | 0,1,2 | 267 | 42 | 12 |
| 10 | 101 | 71 | 30 | 71 | 19 | 10 | 1 | 0,1,0 | 270 | 39 | 11 |

The schedule failed 29.1 to 30.1 % of the requests of each seed; every answered request got what the schedule says. The apps were stopped 60 s after the deploy (70 s in seed 10, where 20 retries were not reached before) and quiescence was reached 94 to 110 s after the deploy. "Most in flight" is the most requests in flight at once at the receiver, each counted from its arrival for the delay the receiver put on it.

| seed | (1) ids / bodies | (2) pod_ms of the 13 apps: records, event log; largest difference of the 39 sums | (3) | (4) per series, in order of arrival | (5) retried, leader changes | (6) readings with a last error / readings |
|---|---|---|---|---|---|---|
| 1 | seq 1 to 71, none missing; 31 ids repeated (most attempts 4), 42 repeated deliveries, bodies identical; every signature verifies | 2380128, 2380128; 2.0 | none | 0 violations | 42, 2 | 64 / 441 |
| 2 | 1 to 71; 33 ids (5), 46; identical | 2361582, 2361595; 64 (of 4800 allowed, a `memory_reserved_mib_ms`) | none | 0 | 46, 2 | 63 / 413 |
| 3 | 1 to 70; 29 ids (6), 45; identical | 2367071, 2367071; 1.0 | none | **13 violations** | 45, 2 | 86 / 410 |
| 4 | 1 to 61; 16 ids (5), 25; identical | 2365544, 2365544; 2.0 | none | 0 | 25, 2 | 71 / 391 |
| 5 | 1 to 71; 31 ids (6), 43; identical | 2361669, 2361669; 2.2 | none | 0 | 43, 2 | 70 / 448 |
| 6 | 1 to 71; 30 ids (5), 42; identical | 2380592, 2380592; 1.8 | none | **13 violations** | 42, 2 | 107 / 424 |
| 7 | 1 to 61; 27 ids (4), 39; identical | 2359514, 2359514; 1.5 | none | 0 | 39, 2 | 57 / 446 |
| 8 | 1 to 61; 28 ids (4), 39; identical | 2374716, 2374716; 0.8 | none | 0 | 39, 2 | 41 / 444 |
| 9 | 1 to 71; 30 ids (4), 40; identical | 2368333, 2368333; 2.0 | none | 0 | 40, 2 | 58 / 420 |
| 10 | 1 to 71; 22 ids (5), 30; identical | 2755887, 2755887; 1.8 | none | **13 violations** | 30, 2 | 74 / 467 |

Allowed in each comparison: 25 ms per pod interval of the quantity (3 intervals per app, 75 ms for `pod_ms`). Every one of the 39 sums per seed was inside it. In all seeds the 30-odd ids that were repeated carried a different `t` on some attempt (`t` is the time of the attempt) and every request's signature verified under the declared secret with `t` within 5 s of the arrival.

## Pass criteria, sentence by sentence

| # | Sentence | Observed |
|---|---|---|
| setup | In-process cluster of 3 voters and 3 workers on the real clock with `every` 10 s and the batch size shortened to 5 by configuration, 10 seeds | As set up; seeds 1 to 10, one after another, each in a new cluster. |
| apps | 12 apps over 3 values of `account` and one app without it, `split_by` `account` | As above (12 labelled, 4 per value, and `d-none`). The batches' `split` values were null, `a`, `b` and `c` in every seed. |
| receiver | By seed the receiver answers `200`, `500` or closes unanswered; 30 % fail; it keeps every body | Table above: 29.1 to 30.1 % of each seed's requests were scheduled to fail, in two ways (500: 9 to 19, closed: 9 to 18 per seed). The receiver kept every body (the support file's `requests()`). |
| kills | The leader is killed twice per seed, once while requests are in flight | Twice per seed, each time another node became leader (so 2 leader changes by the kills; polling saw exactly 2 changes in every seed of run 3). First kill: a request held 2.5 s was in flight (request 17, 18 or 19 held); requests in flight at the receiver just before it: 11 in seeds 1, 2, 3, 5, 6, 7, 8, 9 and 1 (the held one only) in seeds 4 and 10. Second kill: 11, 12, 11, 1, 11, 11, 11, 11, 11, 1 in flight (seeds 1 to 10). New leader after 925 to 1183 ms, the killed node serving again by 986 to 1311 ms after the kill began. |
| (1) | Every `id` received at least once and bodies under one `id` byte for byte the same | Every seed: one cluster id, series 1, seq 1 to N with no seq missing (N in the table), each record's `id` is `<batch id>.<index>`, `id_body_conflicts` empty over 25 to 47 repeated deliveries (86 to 117 requests per seed). "Every id" is read as "every seq from the first to the last was received": the test cannot see an id the cluster sealed and never sent beyond that, and `usage.get()` said 0 undelivered at the end. |
| (2) | After deduplicating on `id`, every quantity of every resource sums to the oracle within 25 ms per pod interval | Run 3: all 39 sums of the 13 apps (`pod_ms`, `cpu_reserved_core_ms`, `memory_reserved_mib_ms` x 13) inside the tolerance in all 10 seeds, over the bodies the receiver answered `2xx` and, separately, over every body it read (table). Also each acknowledged machine record (33 per seed, 36 in seed 10) holds `cpu_capacity_core_ms` and `memory_capacity_mib_ms` equal to the allocatable of its machine times `end - start`, and the machine records are continuous in time (nothing missing or counted twice). Two readings of "the bodies": see "The two sets" below. Quantities without an oracle (`cpu_used_core_ms` and the like) were not compared. Runs 1 and 2: see "Quiescence". |
| (3) | No batch holds more than 5 records or two values of `account`; the app without the label only in batches whose `split` is null | All 10 seeds, all batches: at most 5 records (35 to 42 batches per seed hold exactly 5), one value of `account` per batch and `split` equals it, `d-none` (15 to 18 records) and the machine records only in batches whose `split` is null, no record carrying `account` in a batch whose `split` is null. |
| (4) | For each resource, in order of arrival, each record's `start` equals the `end` of the one before | **False in seeds 3, 6 and 10** of run 3 (13 records each), see "Finding"; true in the other 7. Read per series (kind, resource id, machine labels). |
| (5) | At least 20 retried deliveries and 2 leader changes | Retried deliveries 25 to 46 per seed (table); leader changes: 2 per seed. |
| (6) | `usage.get()` reports 0 undelivered at the end and reported a last error while the receiver was failing | At the end of every seed: `undelivered` 0, `oldest_undelivered` null, `last_error` null. Readings every 400 ms during the run: 41 to 107 readings per seed carried a `last_error`, with the values `500 Internal Server Error` and `http: connection error` (the unanswered closes); the first reading with one came 216 to 1603 ms after the arrival of the first failed request. `undelivered` read up to 11 in seeds 1 to 6 (largest reading); `oldest_undelivered` was set in every reading with batches waiting and null otherwise (no exception in 10 seeds). |
| failing | With the receiver failing longer than the threshold, `usage.delivery_failing` once, `usage.delivery_recovered` once after the next `200` | Run 1, `failing_and_recovered_events_and_usage_test`, `usage_failing_after` 15 s, `every` 10 s: no event before the receiver failed. The receiver then answered 500 and closed alternately for 55 s. One `usage.delivery_failing` (data `{"batch": "<cluster>.1.2", "error": "500 Internal Server Error", "since": ...}`) at 25415 ms after the deploy: 15164 ms after `data.since` (the sealing of the oldest waiting batch) and 25121 ms after the last `200` the receiver had answered; none again until the end of the 55 s. After the receiver was switched back to `200`: the first batch got its `200` 18.7 s later (retries had backed off), and one `usage.delivery_recovered` (data `{}`) came 195 ms after it; 25 s later still exactly one of each event; `usage.get()` then said 0 undelivered, no last error. While failing, 45 of 55 readings carried a last error and `oldest_undelivered` was set whenever `undelivered` was above 0. |
| test | `usage.test()` delivers one batch with no records that verifies | Run 1, same test: `POST /v3/usage-webhook:test` answered `{"ok": true, "message": "receiver answered 200"}`; the receiver got exactly one request with a test id: `<cluster id>.test.1797796596877`, `split` null, `records` `[]`, signed at 1797796596877 and arriving at ...879, signature verifies in Rust under the secret and with `webhook.verify_usage` of the Python SDK (`python3 -I`, `max_skew` 1 h) which returned the same id, `cluster_id`, `split` null and 0 records. With the receiver answering 500 it answered `{"ok": false, "message": "receiver answered 500"}` (not asked by the record). |
| neg | Negative control: a build that deletes a batch when its request is sent loses usage and fails (2) | See below. |

## The two sets of bodies in (2)

The record says the receiver keeps every body it receives and deduplicates on `id`. Summing every body read, a build that deletes a batch when it is sent cannot lose anything, since each batch is sent at least once and the receiver reads it whatever it answers. So (2) is checked twice: over the bodies the receiver answered `2xx` (what a receiver that records a batch only when it acknowledges it has counted) and over every body read. The product passes both (run 3). The negative control fails the first and passes the second (below). The test asserts both.

## Negative control

Mutant: [delete-on-send.patch](../../helpers/VUSE-002/delete-on-send.patch), one added line in `daemon/src/usage/deliver.rs` (`UsageDeliveryTask::tick`): `self.acked.push(seq);` right after `self.running.insert(worker.id(), seq);`, so that the batch is marked acknowledged, and deleted by the next `AckUsage`, when its request is sent. `git apply --check` of the patch passed on the clean tree. Applied (with `python3`; the patch is the `git diff` of that edit), run once: seed 1 only, `test result: FAILED. 0 passed; 1 failed` after 328.2 s. Seed 1 under the mutant: 260 requests, 260 distinct ids, 0 repeated deliveries (88 requests were answered 500 or closed and never sent again), 987 records; false observations:

```
FAIL (2) over the acknowledged (2xx) bodies ... (0 of 39 sums inside the tolerance)
      d-a1 pod_ms: got 473473, oracle 723635.0, diff -250162.0, allowed +-75.0 -> OUTSIDE ...
OBS  (2) over the 13 apps pod_ms 6123208 against 9416195 in the event log
FAIL (2) the acknowledged machine records are continuous: no machine time is missing or counted twice [... gap 11596 ms, 10046 ms, 20501 ms ...]
FAIL (5) at least 20 retried deliveries happened: 0
FAIL (6) usage.get() reported a last error while the receiver was failing: 0 of 1242 readings carried one
```

All 13 apps were short; the 45-s recheck that the test makes when (2) fails saw 264 batches (4 more) and 13 apps still short by 3292987 `pod_ms` in all. Observations (1) and (3), (4), the `usage.get()` end state, and (2) over every body read were true under the mutant. The mutant was reverted with `git checkout -- daemon/src` (`git status` listed only the new files) and not committed.

## `at_most_16_batches_in_flight` (run 1)

`usage_batch_records` 1, the receiver holds each request 2000 ms and answers `200`; 13 apps. 87 requests, 87 distinct batches of one record each, none repeated. Arrivals per second after the first: `{0: 3, 10: 16, 12: 16, 14: 10, 20: 16, 22: 16, 24: 6, 25: 4}`, that is waves of 16 every 2 s at each seal. The most requests in flight at once at the receiver: 16. In the seeded test the most was 11 or 12, since a window there holds 6 to 11 batches.

## Quiescence, and what runs 1 and 2 showed

Run 1 and run 2 waited for a record that ends 12 s after the last pod stopped. In run 2 seeds 4 and 6 the sums of (2) were short: seed 4, `pod_ms` 2356447 against 2420407 in the event log (63960 short; 6 of the 39 sums outside: `d-c1` 154731 against 186346, 31615 short, and `d-c2`, 32345 short, about 10.5 s for each of the 3 pods of each); seed 6, 2360839 against 2392949 (32110 short; 9 of 39 sums outside: `d-a1` 10530 short, `d-a2` 10790 short and a third app 10790 short, about one pod for 10.5 s each). Run 3 waited 32 s (three seals) and no seed was short. I did not show that the missing usage arrived in those extra 20 s: run 2 had no recheck, and run 3, which has one (45 s more of waiting and a recount, printed only when (2) is false), had no shortfall to recount. What was observed is that with the shorter wait 2 of 10 seeds were short by one window of some pods, and with the longer one 0 of 10. Whether usage arrives up to 20 s later than a seal after a stop is therefore an open observation about the product, not a finding.

## Finding: records of one series do not meet when a machine's usage is late

Per series (kind, resource id, machine labels), a record starts after the one before it ended in some seeds of every run:

| run | seeds with (4) false | window with no record (ms after the deploy) |
|---|---|---|
| 1 | 2, 3, 5 | seed 2: [56.5 s, 66.5 s] on r3 and r4; seed 3: [57.3 s, 67.7 s] on r5; seed 5: [52.1 s, 62.2 s] on r4 and r5 (derived from the epoch times of the log lines; the stop time was not printed in run 1) |
| 2 | 2, 4, 6, 8 | seed 2: [56.4 s, 66.8 s] on r4; seed 4: [58.6 s, 68.7 s] on r3; seed 6: [56.8 s, 66.8 s] on r3; seed 8: two windows, [20.7 s, 41.1 s] on r5 and [41.1 s, 51.1 s] on r3 |
| 3 | 3, 6, 10 | seed 3: [56850, 66846] r4; seed 6: [57209, 67707] r4; seed 10: [69060, 79061] r4 |

Run 3, seed 3, exact: deployed at 1797799072420. The series (app, rack r4) of all 13 apps have a record `[1797799118766, 1797799129270]` (for `d-none`: record `...1.47.1`, in batch `...1.47`, `split` null, first arrival 83 at 1797799129422; for `d-b1`: `...1.52.1`, batch `...1.52`, `split` b, first arrival 85, 3 attempts) and the next record of each of them starts at 1797799139266: for `d-none` record `...1.65.0`, for `d-b1` `...1.67.0`, 9996 ms after the one before ended. The series of racks r3 and r5 of the same apps have a record for that window. Seed 6: previous end 1797799441902, next start 1797799452400 (10498 ms), 13 records of rack r4 (`d-a4` `...1.66.0` after `...1.51.0`, `d-b1` `...1.67.0` after `...1.52.1`, ...). Seed 10: previous end 1797799881093, next start 1797799891094 (10001 ms), 13 records of rack r4 (`d-none` `...1.66.0` after `...1.48.1`, `d-a1` `...1.67.0` after `...1.50.1`, ...). The same lines for every seed are in the logs (`FAIL ... (4)` and `(4) a window with no record`).

Involved: no relabel (labels never change in this scenario). No leader change: the kills were at 20.9 s and 34.1 s after the deploy in seed 3 (20.9 s and 34.5 s in seed 6; 15.9 s and 26.8 s in seed 10), the windows are 57 to 79 s. The window contains the apps' stop request in all three seeds of run 3 (stop requested at 60209, 60555 and 70177 ms; last pod stop 60790, 61134 and 70753 ms); the missing records are those of one machine (a single rack) in the window that holds the stop, and the other two racks have their record. In run 2 seeds 2, 4 and 6 the windows (56 to 69 s) also contain the stop (printed: stop at 63, 62 and 61 s). In run 2 seed 8 the r5 window [20.7 s, 41.1 s] holds both leader kills (at 20.9 s and 29.5 s); its r3 window [41.1 s, 51.1 s] holds neither a kill nor the stop (at 60 s), so there the cause is not shown by these numbers. A batch boundary is not the cause: the two records of a series are in different batches, as any two windows are. In time order the same 13 violations (the next record's `start` is not the previous `end`); so it is not an order-of-arrival effect.

The sums of run 3 equal the oracle in these seeds, so the usage of the missing window is in later records of the series; the test did not print the `end` and usage of the record that follows the gap, so that is an inference from equal sums. Reading `state/usage.rs` (`seal`): a record's `start` is the largest `through` over all keys of the resource (`SELECT kind, resource_id, MAX(through) ... GROUP BY kind, resource_id`), and a key with no unsealed usage in a seal (its machine's report had not arrived) gets no record while the resource's other keys do, so its next record starts at the resource's `through` and not where its own last record ended. That is a reading of the code, not something the test shows.

This does not appear when all machines carry the same machine labels (one key per resource and no series to lose a window), which is the VUSE-001 setup; I did not run the seeds that way.

## Other observations (not sentences of the pass criteria)

- "With a backoff from 1 s to 5 min": the wait before a repeat attempt was measured as the gap between arrivals minus the receiver's delay on the failed attempt. Before the second attempt of an id: 12 ms to 1315 ms, medians 136 to 226 ms (seeds 1 to 6); 15 to 26 waits per seed were under 1 s, and in all but one an acknowledgement of another batch completed between the failed attempt and the repeat (the product wakes every waiting batch at any acknowledgement, `usage/deliver.rs`). The exception: run 3, seed 2, batch `...1.53`, attempt 1 (request 91, `500`), repeat 33 ms later (request 93), no other `200` completing in between and no election seen. Longest waits: 4376 ms (seed 6, before attempt 4), 4164 ms (seed 4), 4150 ms (seed 3), 3511 ms (before attempt 5, seed 6), 4138 ms (seed 2). The cap of 5 min was not reached by anything here. In run 1's events test, with 55 s of failure, the first success after the switch came 18.7 s after it.
- Repeats across a leader kill (arrivals of one id with a kill between them, left out of the wait statistics): 14 to 18 per seed where 11 requests were in flight at the kill, 1 where one was. After each kill the new leader sent the undelivered batches again with the same bodies (no `id` with two bodies in any seed).
- Leader changes beyond the planned two appeared in runs 1 and 2 (run 1 seeds 6, 8, 9, 10 saw 3 to 5 changes of leader in polling, run 2 seed 4 saw 5) and in none in run 3.
- 11 to 14 requests per seed (1 in seeds 4 and 10) are in the receiver's list with no answer because the daemon that sent them was killed.
- `GET /v3/usage-webhook` carried `url`, `secret`, `every`, `split_by`, `undelivered`, `oldest_undelivered`, `last_error` and `version` (events test).
- `usage.delivery_failing` came 25.1 s after the last acknowledgement for a threshold of 15 s: the product counts the threshold from the sealing of the oldest waiting batch when that is later than the last acknowledgement (10.3 s after the deploy here).

## Not observed, and other limits

- The default batch size of 100 records, and a batch of more than 5 under the shortened setting, were not observed (5 is the configured size).
- Acknowledgement by a `2xx` other than `200` was not tried; only `200` acknowledged, and `500` and a closed connection did not.
- The backoff cap of 5 min and any wait above 4.4 s were not observed; the first wait of 1 s was not observed except where noted above.
- "Up to 16 batches are in flight at once" was observed only in `at_most_16_batches_in_flight` (16, with a hold of 2 s per request and one record per batch), not in the seeded scenario (11 to 12).
- `split` null for a `UsageWebhook` without `split_by` was not observed (`split_by` was always set). Relabels were not part of this scenario.
- The default failing threshold of 5 min was not run; 15 s was used, as the record allows by configuration.
- The Python SDK verified one body (the `usage.test()` one); the seeded bodies were verified in Rust only.
- `held`, `kind` other than `app` and `machine`, and the usage keys without an oracle were not examined.
- A kill is `Node::shutdown`, not a crash of the process; the in-process cluster's workers kept running their containers.
- The record's sentence "records of one resource arrive in order" is read per series; read per resource it cannot be true with several records per window.
- Runs were not repeated beyond those named: `failing_and_recovered_events_and_usage_test` and `at_most_16_batches_in_flight` were run once each (in run 1); the seeded test three times (twice after corrections of my own checks) and once for the negative control. No flake rate is known.
- Docker machines were not used.
