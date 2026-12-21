# VUSE-001 Records carry exact usage and every label: the second repeat of the first scenario on three Docker machines

This note records what was observed when the first scenario of the record was run a second time on three Docker machines, after the product fix of commit `1e586c2c` ("Cut app and job usage records where their usage was measured; count stopping pods in held"). The first repeat is [VUSE-001-live.md](VUSE-001-live.md); its note and assets are unchanged. The in-process observations are in [VUSE-001.md](VUSE-001.md). No verdict is set here. Numbers are taken from the requests the receiver got ([batches.ndjson](assets/VUSE-001-live-2/batches.ndjson)), from the cluster's event log ([events-all.json](assets/VUSE-001-live-2/events-all.json)) and from the routes named. The scenario was run against the cluster exactly once.

## What was run

- Product tree: `2a1cb0b82e27c04f79da6d1d69e5c01e7338e47b` (`origin/main`, merge of PR #470; it contains `1e586c2c`), branch `t/vuse001-live-2`. `daemon/src` is unchanged. The helpers, this note and the assets are the commit this note sits in.
- Date: 2026-12-21 (UTC). Machines up 07:37:04 to 07:37:54 (50 s). Scenario (driver start to analysis end) 07:38:59 to 07:40:36 (97 s). Another run was using Docker and the CPU of the same laptop at the same time (its containers are prefixed `nca-bl-`; none was touched).
- Binary: `nca 1.2.3`, `nice -n 19 ~/nca123/bin/cg build --release --locked` from `daemon/` (4 min 48 s, `Finished`, no `error` in the log), sha256 `39e5534111615994ac3b3bafc5a3b971c2625e7490e7f2d462fd26f9d01a1668`, the same on the three machines ([environment.txt](assets/VUSE-001-live-2/environment.txt)).
- Environment: host kernel `6.18.58.1-microsoft-standard-WSL2`, host Docker 29.1.3, inner Docker 26.1.5 on each machine, host Python 3.14.4 (the SDK and the driver), receiver Python 3.11.18. Machine image `nca-rel-vnet-machine:1` (reused, not rebuilt). Each machine is a privileged container with systemd: capacity 2.0 cores / 3221225472 bytes, allocatable 1.75 cores / 2523293287 bytes ([machines-before.json](assets/VUSE-001-live-2/machines-before.json)). Windows free disk before the run: 54 GB.
- The machines (Docker network `nca-rel-live-net`, 172.31.240.0/24):
  - m1 `.11`: `nca init`, controller, ingress, machine labels `{ingress: true}`, one voter.
  - m2 `.12`: worker, machine label `live=a`. m3 `.13`: worker, machine label `live=a` (the first repeat had `live=b` on m3).
  - client host `.30` (`nca-rel-live-client`, not a cluster member): the usage receiver, HTTPS :8443 with a test CA that the machines trust. It answers `200`, checks `X-NCA-Signature` by hand and with `webhook.verify_usage` as each request arrives, and appends the request (receive time, every header, raw body) to a file ([receiver.py](../../helpers/live-repeats/receiver.py)).
- Declarations (one `cluster.deploy` of a batch): `UsageWebhook(url="https://172.31.240.30:8443/", secret=Secret("usage-signing-key"), every="10s", split_by="account")` (secret value `dummy-live-secret`); `usage-a`, App, 3 pods, `reserved_cpu` 0.5, `max_cpu` 1, `reserved_memory` 256Mi, `max_memory` 512Mi, labels `account=a env=prod`, **`requires={"live": "a"}`**, `stop_timeout` `2s`, `python -m http.server 8080` with health `/`; `usage-pend`, App, 1 pod needing 64 cores and 1Gi, labels `account=p`; `usage-job`, Job, `reserved_cpu` 1, `max_cpu` 1, `sleep 20`, labels `account=j team=batch`. A job run was triggered at once. `usage-a` was stopped (`POST /v3/apps/usage-a:stop`) 62.0 s after t0. The job and the pending app have no `requires`.
- Commands (from the clone, inside WSL; every cargo command through `nice -n 19 ~/nca123/bin/cg`):
  - `cd daemon && nice -n 19 ~/nca123/bin/cg build --release --locked` (log `Finished` after 4 min 48 s)
  - `bash docs/testing/1.2.3/daemon/helpers/live-repeats/run.sh up` (50 s; 3 machines active; `nca machines --json` showed labels `{ingress: true}`, `{live: a}`, `{live: a}`)
  - `bash docs/testing/1.2.3/daemon/helpers/live-repeats/run.sh vuse` (the scenario, run once; the driver exited 0 with no failed step: [meta.json](assets/VUSE-001-live-2/meta.json), [transcript.txt](assets/VUSE-001-live-2/transcript.txt), [analysis.txt](assets/VUSE-001-live-2/analysis.txt), [results.json](assets/VUSE-001-live-2/results.json))
  - `bash docs/testing/1.2.3/daemon/helpers/live-repeats/run.sh down` (containers, volumes and network of `nca-rel-live` removed; afterwards no container, network or volume with that prefix was left)
- t0 is the `app.created` events of the deploy entry, 1797838742619. The secret was set and the deploy call began 1676 ms before t0 and returned 17 ms after it.
- Helper changes, all in `docs/testing/1.2.3/daemon/helpers/live-repeats/` (test helpers, no product code):
  - `run.sh`: m3 joins with `live=a`; the mode `vuse` writes to `assets/VUSE-001-live-2` (environment variable `LIVE_ASSETS` overrides it) and copies the `up` log there; the mode `vuse-recheck` is removed (the recheck of the first run stays in the folder as `vuse001_recheck.py`, unchanged).
  - `receiver.py`: also records method, path, client address and every request header (before: only the signature header).
  - `common.py`: `save()` creates directories (for `journals/`).
  - `vuse001.py`: rewritten. It only drives the cluster and saves raw inputs, each as early as it exists and again in a `finally` block, with every step guarded so that a fault is printed and remembered instead of ending the run: all received requests, the whole event log (no type filter), `GET /v3/machines` before and after, the job run at its first terminal state and again after `usage.complete` is true (waits up to 60 s for it), `GET /v3/usage-webhook` at the end, the three daemon journals. Its own faults of the first repeat are corrected: the job run is compared after `complete: true`; the stop is the `app.stopped` event, with `held` reported for the last record ending at or before it and for every record ending between it and the last `pod.stopped`; `usage-pend` is looked at 30 s after the deploy without waiting for readiness, and again at the end. `usage-a` has `requires={"live": "a"}` and the driver's checks are for one series.
  - `vuse001_analyze.py` (new): the offline analysis, called by the driver after everything is saved and runnable alone (`python3 vuse001_analyze.py <assets dir>`). It prints each measured number next to the record's bound and "in bounds" / "OUT OF BOUNDS"; it holds the window check of step 4 (below), the seal list with each `end` modulo 10000 ms, `held` around the stop and the stop durations. I tried it before the run on the first run's saved assets (copied output only, nothing written there): it reproduced the first note's numbers (sums 290632 / 145315 / 74401792, 77 records, 3 series, the record `1.23.0` with `pod_ms` 16269 in a window of 6546 ms, `held` 0 pods in the records ending at t0+99940), and on a synthetic copy with an `app.stopped` event it exercised the `held` and stop sections. I also ran the whole driver once against a fake cluster with a virtual clock (nothing in Docker) to find typos; the fake and its output are in `.run/` and not committed. This found one fault of mine: the host re-verification of signatures used `max_skew` 3 h, which fails for the first run's 13-hour-old files; it now uses the age of the signature plus 10 minutes.
  - `vuse001_recheck.py`, `vuse001_windows.py`: unchanged (they belong to the first run's note).
- The admin key is in `.run/live/api_key` (git-ignored). The new assets, the three journals and the helpers were searched for the whole key and for its secret part (none found), and for `nca_` tokens, `nca_v1` and private keys (none found). The journals hold `token.created` / `token.confirmed` audit lines without values.

## The scenario as it fell (event log)

All times are ms after t0. Everything here is from [events-all.json](assets/VUSE-001-live-2/events-all.json) and [job-run.json](assets/VUSE-001-live-2/job-run.json).

- `usage-a`: 3 `pod.scheduled` at +19: `usage-a:0:44` and `usage-a:2:44` on m2, `usage-a:1:44` on m3 (m1 took none). `pod.started` +7447 to +7467, `pod.ready` +7880 (m3) and +8457 (m2), `app.ready` +8457. `app.stopped` +62001 and three `pod.draining` +62001. `pod.stopped` +64547 (`:2:44`), +64625 (`:1:44`), +64674 (`:0:44`). Pod intervals (`pod.scheduled` to `pod.stopped`): 64655, 64606, 64528 ms, 193789 ms in all.
- `usage-pend`: looked at +30004 and +93225 ms: `pending_pods` 1, `running_pods` 0, `ready_pods` 0, message `pod usage-pend:0:pending: no machine has room: needs 64 CPU, 1Gi memory, 0 disk on 386 or amd64 or arm or arm64 or ppc64le or riscv64 or s390x`. It was not looked at between the two moments.
- Job run `r-70b7ac3bd5130fae`: attempt created +19, `run.started` +6129 (`pending_ms` 6110), `run.succeeded` +31201, exit 0, on m1. `started_at` to `finished_at` is 25072 ms for a `sleep 20`. The event log has no `pod.scheduled` of the job's pod.
- 22 requests, 22 distinct batch ids, 42 records (30 `machine`, 7 `app`, 5 `job`). `usage.get()` (`GET /v3/usage-webhook`) at the end: `undelivered` 0, `last_error` null, `version` 1.

## Pass criteria, sentence by sentence

Bounds are the record's. "in bounds" and "OUT OF BOUNDS" are what the driver printed.

| # | Sentence | Measured |
|---|---|---|
| 1 | real clock, `every` 10 s, a receiver that answers `200` | `every` 10000 ms; 22 requests, each answered `200`, none sent twice. The seals are in "Windows" below. |
| 2 | app of 3 pods, `reserved_cpu` 0.5, `reserved_memory` 256Mi, labels `account=a` `env=prod`, placed and stopped at times known from the event log | As above: 3 intervals, 64655 ms (m2), 64606 ms (m3), 64528 ms (m2). In bounds: the 3 pods ran only on machines labelled `live=a` (m2: 2 pods, m3: 1 pod). In bounds: `usage-a` is one record series, machine labels `{live: a}` (7 records). |
| 3 | an unschedulable pod pending for 30 s | In bounds at +30004 ms (`pending_pods` 1, `running_pods` 0) and in bounds at +93225 ms (same). Not looked at in between. |
| 4 | a job run of 20 s with `reserved_cpu` 1 | A run of `sleep 20`, `reserved_cpu` 1: `started_at` to `finished_at` 25072 ms, after 6110 ms pending. |
| 5 | sum of `cpu_reserved_core_ms`, `memory_reserved_mib_ms`, `pod_ms` over the app's records equal the event-log sums within 25 ms per pod interval | In bounds, all three: `pod_ms` got 193789, event log 193789, diff 0 (allowed 75); `cpu_reserved_core_ms` got 96894, event log 96894.5, diff -0.5 (allowed 37.5); `memory_reserved_mib_ms` got 49609984, event log 49609984, diff 0 (allowed 19200). The interval runs from `pod.scheduled` (+19) to `pod.stopped`. |
| 6 | the pending pod adds nothing | In bounds: 0 records of `usage-pend`, 0 `pod.scheduled` events of it. |
| 7 | the job run is in records of kind `job` | In bounds: 5 records, kind `job` only, `resource_id` `usage-job`, labels `{account: j, team: batch}`, machine labels `{ingress: true}` (it ran on m1). |
| 8 | and equals `JobRun.usage` | In bounds, read after `complete: true` ([job-run.json](assets/VUSE-001-live-2/job-run.json), read at +40025 ms): `pod_ms` 31131, `cpu_reserved_core_ms` 31131, `cpu_used_core_ms` 31, `cpu_burst_core_ms` 0, `memory_reserved_mib_ms` 3984768, `memory_used_mib_ms` 6203, `memory_burst_mib_ms` 0, `disk_mib_ms` 0: the same eight numbers as the sums of the job's records. The first read in a terminal state ([job-run-first-terminal.json](assets/VUSE-001-live-2/job-run-first-terminal.json), +32010 ms) said `complete` false with `pod_ms` 27319, 3812 below the final (3812 is the `pod_ms` of the job's last record). |
| 9 | every record of the app carries both labels and its machine labels | In bounds: 7 records of `usage-a`, none with labels other than `{account: a, env: prod}`; one machine-label set `{live: a}`, that of the machines its pods ran on. |
| 10 | for each resource the `start` of a record equals the `end` of the one before | In bounds: 5 series (`usage-a` 7 records, `usage-job` 5, 3 `machine` 10 each); in order of time no gap or overlap (breaks 0); in order of arrival 0 breaks. |
| 11 | no `usage` holds a zero | In bounds: 42 records, none empty, none with a zero, none with `end` not after `start`. |
| 12 | `held` of the app's last record before the stop reports 3 pods, 1.5 reserved cores and 805306368 bytes | In bounds, one record: `.1.18.0`, the last record of `usage-a` ending at or before `app.stopped` (+62001), ends +57394: `held` 3 pods, `reserved_cpu` 1.5, `reserved_memory` 805306368. The event log shows 3 pods placed at +57394. |
| 13 | each batch verifies with `webhook.verify_usage` and the declared secret | In bounds: 22 of 22 verified in the receiver as they arrived (default `max_skew` 5 m), 22 of 22 by hand (HMAC-SHA256 of `<t>.<body>`), 22 of 22 again on the host after the run (`max_skew` = the signature's age plus 10 minutes). |
| 14 | (extra, a sentence of the in-process scenario) one changed byte of the body raises `AuthenticationError` | In bounds: the middle byte of each body xor 1: 22 of 22 raised `AuthenticationError`. |

Also printed: 20 of 21 comparisons in bounds; the one out of bounds is the window comparison below.

## Windows

The check of step 4 of the brief. For each of the 12 app and job records: `end - start`, `pod_ms`, `held.pods`, the number of pods metered in the window (pods of the record's resource and machine labels whose interval in the event log overlaps the window; for the job, the run's attempt from `created_at` to `finished_at`, because the event log has no pod event of the job's pod), and whether `pod_ms` is within 25 ms per pod of that number times `end - start` ("first measure"). As information the driver also compares `pod_ms` with the summed overlap of the pod intervals with the window (same 25 ms per pod; "overlap measure"). The full table is in [analysis.txt](assets/VUSE-001-live-2/analysis.txt).

| record | window (start..end, t0+) | `end - start` | `pod_ms` | `held.pods` | pods in window | pods x window | `pod_ms` minus it | overlap measure |
|---|---|---|---|---|---|---|---|---|
| app `.1.4.0` | 0..7432 | 7432 | 22221 | 3 | 3 | 22296 | -75 (within) | -18 (within) |
| app `.1.7.0` | 7432..17395 | 9963 | 29910 | 3 | 3 | 29889 | +21 (within) | +21 (within) |
| app `.1.10.0` | 17395..27392 | 9997 | 29991 | 3 | 3 | 29991 | 0 (within) | 0 |
| app `.1.13.0` | 27392..37394 | 10002 | 30006 | 3 | 3 | 30006 | 0 (within) | 0 |
| app `.1.16.0` | 37394..47394 | 10000 | 30000 | 3 | 3 | 30000 | 0 (within) | 0 |
| app `.1.18.0` | 47394..57394 | 10000 | 29999 | 3 | 3 | 30000 | -1 (within) | -1 |
| app `.1.20.0` | 57394..67423 | 10029 | 21662 | 0 | 3 | 30087 | **-8425 (outside)** | -2 (within) |
| job `.1.2.0` | 0..127 | 127 | 59 | 1 | 1 | 127 | **-68 (outside)** | **-49 (outside)** |
| job `.1.5.0` | 127..7396 | 7269 | 7269 | 1 | 1 | 7269 | 0 (within) | 0 |
| job `.1.8.0` | 7396..17392 | 9996 | 9996 | 1 | 1 | 9996 | 0 (within) | 0 |
| job `.1.11.0` | 17392..27387 | 9995 | 9995 | 1 | 1 | 9995 | 0 (within) | 0 |
| job `.1.14.0` | 27387..37387 | 10000 | 3812 | 0 | 1 | 10000 | **-6188 (outside)** | -2 (within) |

(Record ids are `2a9e280a-2c1f-4212-8e42-e839c2420e83.1.<n>.0`.)

- 12 app and job records. Within by the first measure: 9. Outside: 3. Outside by the overlap measure: 1.
- Largest excess (`pod_ms` above pods x window): 21 ms, record `.1.7.0` (`usage-a`, window 9963 ms, `pod_ms` 29910, 3 pods). No record holds `pod_ms` above pods x window by more than 21 ms (the first repeat had 12 of 38 above, up to 9723 ms for one pod).
- Largest shortfall: 8425 ms, record `.1.20.0` (`usage-a`, window 10029 ms, `pod_ms` 21662, 3 pods).
- The three records outside by the first measure:
  1. `usage-a` `.1.20.0`, window t0+57394 to t0+67423, the record around the stop: the three pods stopped at +64547, +64625, +64674, inside the window. Its `pod_ms` 21662 is 2 ms from the overlap of the three pod intervals with the window (21664). The numbers show a window in which the pods stopped part-way; `held` is 0 pods, as the event log has no pod placed at its end.
  2. `usage-job` `.1.14.0`, window t0+27387 to t0+37387: the job's attempt finished at +31201, inside the window. `pod_ms` 3812 is 2 ms from the overlap with `created_at` to `finished_at` (3814). `held.pods` 0.
  3. `usage-job` `.1.2.0`, the first record of the job, window t0 to t0+127: `pod_ms` 59 of a window of 127 ms, with an attempt `created_at` at +19 (overlap 108). It is the first record of a new resource and reads low, which is the first of the plan's known edge cases; the numbers do not show why it holds 59. Its `end` (t0+127, 2746 modulo 10000 ms) is also not at a multiple of 10 s: this record is shorter than any other.
- The first `usage-a` record (window 7432 ms, 3 pods) holds 75 ms less than pods x window (within the bound of exactly 25 ms per pod) and 18 ms less than the overlap measure; the pods were placed 19 ms after t0 and the window starts at t0.
- Seals, as the distinct record `end` values (ms after t0; in brackets the `end` modulo 10000 ms of the absolute time; then the gaps between consecutive ends of the series):
  - `app` records: 7432 (51), 17395 (14), 27392 (11), 37394 (13), 47394 (13), 57394 (13), 67423 (42). Gaps between consecutive ends: 9963, 9997, 10002, 10000, 10000, 10029.
  - `job` records: 127 (2746), 7396 (15), 17392 (11), 27387 (6), 37387 (6). Gaps: 7269, 9996, 9995, 10000.
  - The `app` and `job` ends differ by 36, 3, 5 and 7 ms at the same boundary; the `app` series and the `job` series are each continuous.
  - `machine` records (30, 10 per machine, the three machines share their ends): 449 (3068), 9450 (2069), 19451 (2070), 29459 (2078), 39452 (2071), 49451 (2070), 59447 (2066), 69447 (2066), 79464 (2083), 89488 (2107). Gaps: 9001, 10001, 10008, 9993, 9999, 9996, 10000, 10017, 10024. After the first, each machine `end` lies 2066 to 2107 ms after a multiple of 10 s; the `app` and `job` ends lie 6 to 51 ms after one (except the job's first).
  - The 30 `machine` records: `cpu_capacity_core_ms` differs from allocatable cores x `end - start` by more than 1 in 0 of them (extra comparison).
- Receive time minus the latest `end` in the batch (from `recv_ms` in `batches.ndjson`): the batches of `app` and `job` records arrived 2212 to 2254 ms after their `end` (the first batch of the job, `end` t0+127: 520 ms); the batches of `machine` records arrived 153 to 200 ms after their `end`. With `split_by` `account` the records of `account` a (app), j (job) and the machine records (no account) are in three different batches in every window, so each batch holds one `end`.
- The plan's known edge cases, by name: the first record of a new resource reading low (job record `.1.2.0` above, and by 75 ms the first `usage-a` record); a report that arrives between a boundary and the seal (the numbers show no record that looks like it: no record is above pods x window by more than 21 ms); clock differences between machines (the three machines are containers on one kernel and one clock, so none could appear).

## `held` around the stop

- `app.stopped` +62001. `pod.stopped` +64547, +64625, +64674 (the last one: +64674).
- The last `usage-a` record ending at or before `app.stopped`: `.1.18.0`, end +57394, `held` 3 pods, `reserved_cpu` 1.5, `reserved_memory` 805306368; the event log shows 3 pods placed at +57394.
- Records ending between `app.stopped` and the last `pod.stopped` (+62001 to +64674): **none**. The next `usage-a` record, `.1.20.0`, ends at +67423, 2749 ms after the last `pod.stopped`; it reports `held` 0 pods, 0.0 reserved cores, 0 bytes, and the event log shows 0 pods placed at +67423. No `job` or `machine` record ends in that interval either (the job ends are +37387 and earlier; the machine ends are +59447 and +69447).
- So `held` of a record that ends while pods are stopping was not observed in this run: with the stop taking 2.5 to 2.7 s, no seal fell inside it.

## How long the stop took

Declared `stop_timeout` of `usage-a`: 2 s (2000 ms). From `app.stopped` (+62001) to `pod.stopped`: 2546 ms (`usage-a:2:44`, m2), 2624 ms (`usage-a:1:44`, m3), 2673 ms (`usage-a:0:44`, m2). `pod.draining` of the three pods at +62001, 0 ms after `app.stopped`. The stop request of the driver was at +62000. (The first repeat measured 10.1 s on three machines; measured only, not diagnosed.) The only `WARN` in the three journals is on m2 at 07:40:07 (t0+64.6 s, while the pods stopped): `pod interface guard incomplete; retried every pass error=unavailable: container ... is not running`; m1 and m3 have none ([journals](assets/VUSE-001-live-2/journals/)).

## Not observed, and other limits

- One run. The scenario was run once; nothing says how often the numbers above repeat. In particular the fast start (all three pods ready by +8457 ms against 54.2 s in the first repeat) and the stop (2.5 to 2.7 s against 10.1 s) differ from the first repeat; the reason was not looked for.
- A record ending while the pods were stopping (the case of the `held` fix) did not occur, see above.
- The pending pod was looked at twice (+30004 and +93225 ms), not continuously.
- The job's pod interval is not in the event log; the window check for the job uses the run's attempt `created_at` to `finished_at`, an assumption of mine. The job records sum to `JobRun.usage` exactly (31131 ms).
- A report arriving between a boundary and the seal: not looked for beyond the distinct `end` values. Clock differences between machines: the three machines share one host clock.
- Not part of the repeat and not run here: the relabel, the volume stopped for 60 s, `usage_days` without a webhook, the negative control (run in-process), a retried batch (none was sent twice).
- One voter (m1): a leader change was not tried.
- The laptop was shared with another run that was using Docker and the CPU; load was not measured.
