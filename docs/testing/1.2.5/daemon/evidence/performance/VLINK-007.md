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
