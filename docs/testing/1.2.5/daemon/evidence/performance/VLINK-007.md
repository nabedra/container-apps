# VLINK-007: the website gets an answer quickly

First check of the record, 2026-12-22, 14:16 to 15:37 (laptop clock). Expectations and scripts were
committed before the first run (`9abf2a51`, `helpers/VLINK-007/EXPECTED.md`).

## Read this first

1. **Record against plan and `docs/api/v3.md`.** Record: "the cluster asks again 2 s after an empty
   answer". Plan 1.2.5 section 4 and v3.md: the next call "starts 2 s after the last one started" (v3: "2
   seconds after that call started"). The product does the second. Seen from the website, the next call
   arrived 1,937 to 1,961 ms after an empty answer was sent (median 1,948) and 1,991 to 2,013 ms after the
   previous call arrived (median 2,001). Both are inside the tolerances fixed before the run.
2. **The record gives no number for "immediately" and "as soon as it is ready".** The check fixed 300 ms and
   400 ms; the largest values seen were 127 ms and 159 ms.
3. **Load.** The idle part of the first kind of website started at a 1-minute load of 11.68, not below 8:
   the gate waited its 15 minutes (902 s) and ran. The other counted parts started below 8.
4. **A leader change nobody caused** happened during (1), at a load of about 6.5. It cost one request
   3,954.6 ms. p95 was not affected.

## What ran

- Product: release build `nca-125-5b6b96b6`, SHA-256
  `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)`.
  `git diff --stat 5b6b96b6 8a44782f -- daemon sdk scripts aws-handler` is empty.
- 3 machine containers (controllers, 4 CPUs and 4 GiB each), the shared test website, one app `web` with 2
  pods. netem 25 ms on both interfaces of the firewall: TCP connect from a machine to the website 50.8 to
  54.6 ms (the first tries of m1 and m2 in the probe at the end: 76 ms).
- The laptop was shared: other runs' clusters were up throughout (about 40 containers on the host).

| Part | Started | Load at start | Load max during | Samples with a compile job |
|---|---|---|---|---|
| direct timing | 14:27:40 | 7.71 | not sampled | not sampled |
| (1) website answers at once | 14:27:50 | 7.43 | 24.33 | 0 of 55 |
| idle, answers at once | 14:52:06 | 11.68 (forced) | 21.67 | 0 of 30 |
| (2) website holds | 15:05:49 | 7.86 | 8.48 | 0 of 47 |
| idle, holds | 15:13:39 | 0.94 | 3.29 | 0 of 31 |
| control | 15:19:32 | 3.17 | 12.96 | 30 of 100 |

The samples are one every 10 s. Ends of the parts, `uptime` load averages: (1) 24.65, 17.89, 18.67; idle at
once 18.83, 14.82, 14.95; (2) 1.02, 4.93, 9.75; idle hold 3.29, 2.87, 7.40; control 8.76, 8.67, 7.95.

## Tester's reading

### Pass criteria

| Sentence | Observed |
|---|---|
| "On the laptop with a 1-minute load average below 8 at the start, release build" | Release build: true. Load: true for (1), (2), the second idle part and the control; **false for the first idle part (11.68)** |
| "a cluster of 3 Docker machines and the test website, with a delay of 25 ms each way" | True |
| "The time runs from the moment the website has the request to the arrival of its answer" | Measured so, by the website's monotonic clock. The driver's own timing was 1.6 to 13.1 ms longer |
| (1) 100 `GET /v3/apps`, 3 to 6 s after the previous answer; p95 at most 3 s | **True**: p95 1,980.4 ms. 100 of 100 answered 200; pauses 3.006 to 5.971 s; 1 request over 3 s |
| (2) the same 100 requests; p95 at most 0.5 s | **True**: p95 159.9 ms. 100 of 100 answered 200; none over 0.5 s |
| (3) 5 idle minutes: first kind at most 150 calls | **True**: 150 (exactly the bound), 30 in each minute |
| (3) second kind at most 12 | **True**: 10, plus 1 already held when the window began |
| Report minimum, p50, p95 and maximum | Below |
| Negative control fails (1) | **True**: p95 6,952.2 ms, 98 of 100 over 3 s |

| Time, ms | min | p50 | p95 | max |
|---|---|---|---|---|
| (1) at once | 185.1 | 879.5 | 1,980.4 | 3,954.6 |
| (2) holds | 154.8 | 156.6 | 159.9 | 164.9 |
| control, at once | 225.7 | 5,316.4 | 6,952.2 | 10,973.3 |

In (1) and (2) each request was given once and answered once (`given` 1, `count` 1).

### Sentences of the specification

| Sentence | Observed |
|---|---|
| "asks again 2 s after an empty answer" | True within the tolerances, see point 1 above (150 calls, 149 gaps) |
| "immediately after an answer that held requests" | True: the next call that asks arrived 101 to 127 ms after the website sent the requests (99 cases in (1); the hundredth, on a new leader's first call, 102 ms) |
| "the cluster waits for it" (held calls, up to 30 s) | True: the 9 calls that ended in the idle part were held 30,000.4 to 30,000.8 ms, none closed by the cluster, each answered 200 |
| "and asks again immediately" | True: after a held call ended empty, the next arrived 102 to 105 ms later (9 gaps); after one that gave a request, 101 to 106 ms (99 cases) |
| "An answer is sent as soon as it is ready" | True: from the website sending a request to the arrival of the call with its answer, 102 to 159 ms in (1) (100 cases) and 102 to 111 ms in (2) (99 cases; the first request's call is outside the part's log and took 103 ms) |
| "when the request itself takes less than 100 ms on the cluster" | The condition holds: 100 direct `GET /v3/apps`, 3.20 to 7.17 ms |
| "A link that is idle makes at most 30 calls a minute" | True: 30, 30, 30, 30, 30 (most in any 60 s: 30) and 2, 2, 2, 2, 2 |

In all five linked parts the link was `connected` before and after, no call was answered with anything but
200, the cluster closed none, at most 2 calls of the link were in flight, and the website recorded no
protocol violation.

### Negative control

`helpers/VLINK-007/control.patch` (the next asking call always 10 s after the last one started), SHA-256 of the
binary `7eb5f24042849f6606c3ad35af0a10c8923f315873e540522406a2a228a1a9d8`, put on all three machines (the
running processes had that sum) and the daemons restarted. Asking calls arrived a median 10,001 ms apart (min
9,992). It fails (1).

### Leader changes

The calls moved from m1 to m3 at 14:28:27 in (1). m2 and m3 logged `election timeout expired` at 14:28:24 and
14:28:26. No call reached the website between 14:28:22.589 and 14:28:27.311; the request handed over at
14:28:23.570 was first sent 3,793.5 ms later and answered in 3,954.6 ms. Nothing was done to the cluster. In
the control there were elections again (15:25:08, calls moved to m2; 15:33:46). The journals of m1, m2 and m3
hold 25, 72 and 36 `failed to send a heartbeat` lines over the run. The cause was not established; the laptop
was shared and loaded. Excerpts: `assets/VLINK-007/leader-change-*.log`.

## Harness, and what ran twice

No counted part ran twice.

- The fixture's `selftest.py` ran twice before the cluster was used: `88 ok, 2 BAD` at a load of about 20
  (only the last line was kept, so the two are not named), then `90 ok, 0 BAD`.
- The `deploy` step ran twice: the first accepted deploy was followed by a failure to write the step's own
  file (the directory was missing). The second sent the same declaration.
- Before the counted parts, a harness check set the delay, probed the connect time and sent one `GET /v3/apps`
  through the link (879 ms), then removed the delay. Not counted.
- `quiet` was set at 14:18 and set again at 15:16, because a hold lapses after 60 minutes and the run was not
  over. Released at 15:37.
- In `summary.json`, `requests_given_on_an_answer_call` counts requests given on any call with `wait` 0: in
  (1) that is the new leader's first asking call. `leader_term` holds no term (the field read does not exist).

## Not covered

- How long after an empty answer the cluster, not the website, saw the next call start.
- Requests other than one `GET /v3/apps` at a time on a cluster with one app: no writes, no large answers, no
  queue of requests.
- A website that holds for less than 30 s, a website that keeps its connections open, more than one link.
- An idle time longer than 5 minutes for each kind.

## How to run it again

From a clone, with a release build `B` of the commit under test:

```bash
export FIX_PREFIX=nca-l7 FIX_SUBNET=172.31.187
S=docs/testing/1.2.5/daemon/helpers/shared; H=docs/testing/1.2.5/daemon/helpers/VLINK-007
bash $S/cluster.sh up --binary $B --controllers 3 --workers 0 --token a
eval "$(bash $S/cluster.sh env)"; mkdir -p $FIX_WORK/out/v; python3 $H/run.py $FIX_WORK/out/v deploy
bash $H/run.sh $FIX_WORK/out/v
~/nca127/bin/build <ref> <control binary> $H/control.patch      # before run.sh if the laptop is shared
bash $H/control.sh $FIX_WORK/out/v <control binary>
python3 $H/analyze.py $FIX_WORK/out/v
~/nca127/bin/quiet off; bash $S/cluster.sh down
```

Raw results: `assets/VLINK-007/` (`summary.json`, one JSON and one gzipped call log per part, the run logs).

## On the commit that ships

Run on 2026-12-23, 09:24 to 10:12 (laptop clock), on F (`release/1.2.5` at `982a4fc9`). A check of a new
commit: no attempt of the record, no rerun, no part run twice. What differs from the first check was
committed before the run (`a36022e0`, `helpers/VLINK-007/final/EXPECTED.md`). The sections above are the
first check's and are unchanged.

### Read this first

**Changes to the committed check** (all in `helpers/VLINK-007/final/`):

- `control.patch` remade: the committed one no longer applies (PR #634 added lines beside it). Same two edits.
- `run.py`: the gate of a counted part waits up to 60 minutes for a load below 8 (was 15), and records the
  CPU use of containers that are not the check's.
- `run.sh`, `control.sh`: the path to the shared fixture (one directory deeper).
- Beside the check, not part of it: the laptop hold was renewed every 10 minutes.

**Texts that do not agree, and what was checked:**

1. Record: "the cluster asks again 2 s after an empty answer". `docs/api/v3.md` on F: "asks again 2 seconds
   after that call started". The product does the second. Both checked, both inside the tolerances.
2. Record: "a 1-minute load average below 8 at the start". `READINGS.md` reads it as the start of the check.
   This run held the stricter form: every counted part, idle parts included, started below 8.
3. The record gives no number for "immediately" and "as soon as it is ready": the 300 ms and 400 ms of the
   first check.

### What ran

- Product: `nca-125-6b8e39dc`, `nca 1.2.5`, SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the sum of the running process on all
  three machines. `git diff --stat 982a4fc9 HEAD -- daemon sdk scripts aws-handler` is empty.
- 3 machine containers (controllers, 4 CPUs and 4 GiB each), the shared test website (self-test `94 ok, 0
  BAD`), one app `web` with 2 pods, netem 25 ms on both interfaces of the firewall. TCP connect from a machine
  to the website 50.7 to 51.7 ms (the first try of m2 and of m3 at the start: 76 ms).
- At every gate: no compile job, and one container that was not this check's
  (`buildx_buildkit_nabedra-meter-arm-verify0`, 0.00 % CPU).

| Part | Started | 1-min load at start | Highest during | Samples with a compile job (another project's) | `uptime` load at end |
|---|---|---|---|---|---|
| direct timing | 09:24:59 | 6.12 | not sampled | not sampled | 5.71, 6.50, 7.15 |
| (1) website answers at once | 09:25:12 | 5.25 | 5.25 | 13 of 55 | 4.07, 3.17, 4.94 |
| idle, answers at once | 09:35:25 | 2.05 | 8.20 | 19 of 31 | 8.20, 3.89, 4.44 |
| (2) website holds | 09:41:11 | 4.19 | 5.42 | 0 of 47 | 4.75, 2.89, 3.47 |
| idle, holds | 09:49:03 | 4.45 | 7.31 | 15 of 31 | 6.42, 4.00, 3.75 |
| control | 09:55:26 | 6.22 | 7.96 | 57 of 101 | 2.35, 2.80, 3.04 |

### Tester's reading

| Sentence of `pass_criteria` | Observed | First check |
|---|---|---|
| "On the laptop with a 1-minute load average below 8 at the start, release build" | True, for every counted part; the shipping build | One idle part began at 11.68 |
| "a cluster of 3 Docker machines and the test website, with a delay of 25 ms each way" | True | True |
| "The time runs from the moment the website has the request to the arrival of its answer" | Measured so (website's monotonic clock); the driver's own timing was 1.5 to 8.6 ms longer | 1.6 to 13.1 ms |
| (1) 100 `GET /v3/apps`, 3 to 6 s after the previous answer; p95 at most 3 s | **True**: p95 1,877.9 ms; 100 of 100 answered 200; pauses 3.005 to 5.971 s; none over 3 s | p95 1,980.4 ms; 1 over 3 s |
| (2) the same requests, website holds; p95 at most 0.5 s | **True**: p95 161.1 ms; 100 of 100 answered 200; none over 0.5 s | p95 159.9 ms |
| (3) 5 idle minutes, first kind at most 150 calls | **True**: 150 (the bound), 30 in each minute | 150 |
| (3) second kind at most 12 | **True**: 10, plus 1 already held when the window began | 10, plus 1 |
| "Report minimum, p50, p95 and maximum of (1) and (2)" | Below | |
| "Negative control: a build that always waits 10 s between calls fails (1)" | **True**: p95 6,959.0 ms, 100 of 100 over 3 s | p95 6,952.2 ms, 98 over 3 s |

| Time, ms | min | p50 | p95 | max |
|---|---|---|---|---|
| (1) at once | 181.9 | 887.5 | 1,877.9 | 2,150.2 |
| (2) holds | 154.7 | 156.9 | 161.1 | 165.5 |
| control, at once | 4,031.0 | 5,448.3 | 6,959.0 | 7,897.1 |

In (1), (2) and the control each request was given once and answered once (`given` 1, `count` 1).

| Sentence of the specification | Observed | First check |
|---|---|---|
| "asks again 2 s after an empty answer" | Answer sent to next arrival 1,938 to 1,952 ms (median 1,947); arrival to arrival 1,996 to 2,006 ms (median 2,001); 149 gaps | 1,937 to 1,961; 1,991 to 2,013 |
| "immediately after an answer that held requests" | The next asking call arrived 101 to 117 ms after the requests were sent ((1), 100 cases) and 101 to 106 ms ((2), 99) | 101 to 127 |
| "the cluster waits for it" (held calls, up to 30 s) | 9 calls ended in the idle part, held 30,000.4 to 30,003.4 ms; none closed by the cluster; each 200 | 30,000.4 to 30,000.8 |
| "and asks again immediately" (after a held call) | After an empty one 102 to 103 ms (9 gaps); after one with a request 101 to 106 ms | 102 to 105; 101 to 106 |
| "An answer is sent as soon as it is ready" | Website sends the request to arrival of the call with its answer: 102 to 120 ms ((1), 100 cases), 102 to 111 ms ((2), 99) | 102 to 159 |
| "when the request itself takes less than 100 ms on the cluster" | The condition holds: 100 direct `GET /v3/apps`, 3.27 to 9.34 ms | 3.20 to 7.17 |
| "A link that is idle makes at most 30 calls a minute" | 30, 30, 30, 30, 30 (most in any 60 s: 30) and 2, 2, 2, 2, 2 | the same |

In the five linked parts the link was `connected` before and after, every call was answered `200`, the cluster
closed none, at most 2 calls were in flight, and the website recorded no protocol violation. The calls with
`wait` 0 were the ones that brought answers (100 in (1), 100 in (2), 100 in the control, none in the idle
parts); none without answers, so no call to learn the website's clock fell into a counted part.

### Negative control

`helpers/VLINK-007/final/control.patch` on `982a4fc9`, built with the shipping profile (no `FAST=1`), binary
SHA-256 `f1f47529ec631357fe8ddce609bcae173815b94f5446af571987d70a67de3f5b`, running on all three machines.
Asking calls arrived a median 10,001 ms apart (9,997 to 10,006). It fails (1).

### Journals

m1 led in every counted part. The only elections were at cluster creation and after the control's restart of
all three daemons (09:54:07 to 09:54:08, before the control part). m1 logged `failed to send a heartbeat` 14
times (1 before the counted parts, 4 in (1), 7 in (2), 2 in the control), none followed by an election; m2 and
m3 logged no warning. No product defect was seen against a sentence of this record. One other line, not
followed up: at 09:11:25, right after the joins, m1 warned once that machine 2 "does not answer over the
overlay".

### Not covered

As in the first check: how long after an empty answer the cluster (not the website) saw the next call start;
requests other than one `GET /v3/apps` at a time; writes, large answers, queues; a website that holds under
30 s or keeps connections open; more than one link; idle longer than 5 minutes.

### How to run it again

As above, with `final/run.sh`, `final/control.sh` and `final/control.patch` in place of the three files
beside them (`final/run.sh` calls `final/run.py`); `analyze.py` is unchanged.

Raw results: `assets/VLINK-007/final/` (summary, one JSON and one gzipped call log per part, run logs, the
three journals). Searched for the admin key, the link's code, key and token: none found (the same search
does find the website's own copies).
