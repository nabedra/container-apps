# VLINK-005: A broken link comes back by itself

Run on 2026-12-22, 16:26 to 18:08 UTC (check) and 18:11 to 18:27 UTC (control). Each scenario ran once; no
counted part ran twice.

| | |
|---|---|
| Product | `release/1.2.5` at `8a44782f`, release build of `5b6b96b6` (no difference in `daemon`, `sdk`, `scripts`, `aws-handler`), SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)` |
| Control | the same commit with [control.patch](../../helpers/VLINK-005/control.patch), SHA-256 `48a3e5fb8e6456e0485575fa0a6e0684fb0d3416975f7fdc4e49e8a175e42bdf` |
| Cluster | 3 controllers, 2 workers (machine containers, 4 CPUs, 4 GiB), the fixture's firewall and website, one link of scope `admin`, `web` with one pod on each worker |
| Expectations | [EXPECTED.md](../../helpers/VLINK-005/EXPECTED.md), committed (`92837463`) before the first run and not changed since |
| Raw results | [full/results.json](assets/VLINK-005/full/results.json), [control/results.json](assets/VLINK-005/control/results.json); times of every request to the app, calls at the website, controller journals and the capture's SYN lines beside them |

## Conflicts and readings

1. **"The three controllers are restarted at once"** does not say daemons or machines. Checked: the three
   controller machines were restarted at once (`docker restart`, three commands together), so the bound covers
   their boot. The daemons alone were not restarted.
2. **Pauses**: the pass criteria say 1 s to 31 s, the specification "at most 30 s", plan and code 25 s. All
   observed pauses are at most 25.003 s, so the three agree here.
3. **"Another one takes over"** (specification) against what `kill -9` does under systemd: the unit restarts
   the daemon after 2 s (`daemon/src/install.rs`, `RestartSec=2`). See sentence (1).
4. **"No request to the app failed"** is read as: none from the start of a scenario's clock to the end of its
   observation. A request failed when it did not end in `200` within 2 s.

## Tester's reading, sentence by sentence

| # | Sentence | Observed | What was seen |
|---|---|---|---|
| S | 3 controllers, 2 workers, the firewall; a `GET /v3/apps` waiting at all times during each scenario; the app on the 2 workers asked 10 times a second from inside | true | 61,262 requests in 6,126 s through the ingress of `m4`. The website answered every call at once |
| 1 | `kill -9` of the daemon that calls: the next answer at most 15 s later | true | **3.86 s** (longest gap 3.58 s). Load 31.5, after 30 minutes of waiting. `m1` (the leader) was killed; systemd started it again 2 s later; it stood for election at once and led again (term 5, 3.2 s after the kill). **No other controller took over**: the answer came from `m1` |
| 2 | that machine loses its network, nothing closed: at most 15 s | true | **4.32 s** (longest gap 4.24 s). Load 24.6, after 30 minutes of waiting. `m3` led 4.2 s after the cut and answered. `m1` rejoined afterwards |
| 3a | website stopped for 10 minutes: the next answer at most 35 s after it is back | true | stopped 600.0 s; **6.05 s** after the start. Load 8.6 |
| 3b | while it was down the capture shows pauses of 1 s to 31 s | true | 27 refused attempts, none accepted. First 1.002 s after the stop, then 2.0, 4.0, 8.0, 16.0 s and 23 times 25.0 s (the last of these ends in the accepted one). Largest 25.003 s. All by `m2` |
| 4a | `500` for 2 minutes, then `401` for 2 minutes: at most 35 s after it answers normally | true | **14.81 s**. Load 8.3 |
| 4b | `nca link list` named each reason | true | `500`: 12 of 12 listings `failing`, `platform.test answered 500 Internal Server Error`. `401`: the listing 5 s after the switch still named the 500 (no call had met the 401 yet), the other 11 of 11 `platform.test refused this cluster's key (401): the link was ended there. Remove it here (...), or link again with a new token` |
| 5 | the three controllers restarted at once: at most 60 s after the last one started | true | **3.52 s** after the last container started (5.30 s after the command; longest gap 5.15 s). Load 7.6. The daemons stopped cleanly, started again, `m2` led at 18:07:42.5 (term 10) |
| A1 | after each, the link has the same ID and scope | true | `link_f23baac24159`, `admin`, `connected` after each. One key (one SHA-256) on all 30,123 calls; the code on the two `check` calls and the first link call only |
| A2 | after each, no request to the app failed | **false for (4)**; true for (1), (2), (3), (5) | (1) 0 of 732, (2) 0 of 803, (3) 0 of 6,324, **(4) 12 of 2,786**, (5) 0 of 461. See below |
| C | a build that stops trying after 10 attempts fails (3) | true | stopped 600.0 s; **no answer within 150 s** of the start; 10 attempts, then none; see below |

### The failed requests to the app

28 of 61,262 requests of the whole run failed, all as timeouts of 2 s:

| When (UTC) | Failed | What was going on |
|---|---|---|
| 16:26:47 | 2 | no fault: waiting for the load before (1) |
| 16:27:56 to 16:28:02 | 14 | no fault: the same wait. A leader change nobody caused had happened 40 s earlier (16:27:14) |
| 17:53:42.9 to 17:53:45.3 | 12 | (4), 58 s after the website began to answer `500` |

The cause was not established. Around 17:53:42 the journals of `m2` (the leader), `m4` and `m5` show no
restart, no leader change and no container event, and the failed requests were sent on time (`late_ms` at most
1.2). The same failure came twice with no fault at all, under loads of 25 to 50; during (4) the load was 8 to
12. Nothing observed ties it to the state of the link; the sentence as worded was not met in (4).

## Control

The build under test plus four lines in the loop (no call once 10 calls in a row have failed), on a fresh
cluster from the same script, scenario 3 only, load 2.3. The capture shows 10 refused attempts, at 0.0, 1.0, 3.0,
7.0, 15.0, 31.0, 56.0, 81.0, 106.0 and 131.0 s after the stop, all by `m1`, and none in the remaining 469 s or
after the website came back. No answer arrived within 150 s of its start. `nca link list` showed `failing`
(`Connection refused`) in all ten listings during the outage and still after the website was back. The app: 0 of
7,711 requests failed in the scenario, 0 of 8,203 in the control run.

## Other things seen

- **A worker that has just joined takes no pod.** In three of three fresh clusters a deploy made right after
  the last `nca join` put both pods of `scale=2` on `m4`, although `m5` showed `active` (in the second cluster
  and the third it was waited for). The scheduler places only on machines the leader knows alive
  (`daemon/src/scheduler/mod.rs:537`). The pods stayed together for the 5 minutes watched; deploying again later
  put one on each. Not part of this record.
- **Leader changes that no fault caused**: 16:27:14 (`m1`, term 4) and 17:31:34 (`m2`, term 8), while the
  1-minute load was above 20. The link went on.
- **The `401` text advises removing the link** ("the link was ended there. Remove it here ...",
  `daemon/src/link/mod.rs:583`) although the cluster keeps trying, and here it came back by itself once the
  website stopped answering `401`.
- In `results.json`, `leader_at_60s` of scenario 2 is `m1`: that is the isolated machine's own stale view, the
  script asked it first. The leader was `m3`.

## Faults of the harness, and what ran twice

No scenario ran twice. Four starts ended before any fault was injected:

1. and 2. `web` was deployed right after the joins, both pods landed on `m4` and the precondition could not
   hold (the first driver had no wait for the machines, the second did). The check now deploys again until
   there is one pod on each worker (`db50ab5d`, `a416af17`).
3. The fixture's website self-test printed `89 ok, 1 BAD` once at a load of 37 and the script stopped; run by
   itself right after, and at the next start, it printed `90 ok, 0 BAD`. Which line failed was not kept.
4. The full run then used the cluster of the second start (`REUSE=1`), on which nothing had been injected.

Also: the first bring-up was started with 11 clusters on the laptop (the brief says wait below 10; 9 were
counted 19 minutes before); the cluster of the full run was brought up with 9. My queued control build was stopped before scenario 1 so that it would not compile during a
counted part, and queued again after the run. Scenarios 1 and 2 started above a load of 8 after the 30 minutes
the rules allow; scenarios 3 and 4 read 7.87 and 7.02 at the gate and 8.57 and 8.26 twelve seconds later.

## Not covered

- "Hangs" (specification): no daemon was suspended.
- A takeover after `kill -9` when the killed daemon stays down.
- A platform that drops packets or holds a call without answering. By the code a call is given up after 40 s
  (`daemon/src/link/mod.rs:39`) and the pause after it is up to 25 s (`:44`), so "works again within 35 s of the
  platform's return" is not evident for a platform that hangs rather than refuses. Not observed either way.
- Outages longer than 10 minutes, a website that holds calls open, more than one link, restarting the daemons
  only, a real network or virtual machines, arm64.

## Run it again

```bash
S=docs/testing/1.2.5/daemon/helpers/VLINK-005
bash $S/run.sh ~/nca127/rel/nca-125-5b6b96b6 ~/nca127/t-l5/.run/full
~/nca127/bin/build 8a44782f ~/nca127/rel/t-l5/nca-control $S/control.patch
bash $S/run.sh ~/nca127/rel/t-l5/nca-control ~/nca127/t-l5/.run/control 3
```

## Scenario (4) once more

2026-12-22, on GitHub-hosted runners through the `record` workflow, to find out why 12 requests to the app
failed. Scenario (4) ran once. It is the second of the record's two attempts.

| Run | What | URL |
|---|---|---|
| R0 | rehearsal of the harness: same cluster, **no fault injected** | https://github.com/nabedra/container-apps/actions/runs/51189267388 |
| R1 | the diagnosis: a 240 s baseline, then scenario (4) | https://github.com/nabedra/container-apps/actions/runs/51191736402 |

| | |
|---|---|
| Product | `release/1.2.5` at `0d32e205`; the runs built `630d5cf2`, which differs from it in `docs/` only. Release binary SHA-256 `fb2e65d7a559de5a4eedb6d2aed54bf5554d7df34824832b9f8ba24e2c8ff361`, `nca 1.2.5 (admin API v3)` |
| Host | Ubuntu 26.04.1, kernel 7.0.0-1024-azure, 4 CPUs, 15,983 MiB, Docker 29.4.2; nothing else on it |
| Cluster | as in the first check: 3 controllers, 2 workers (machine containers, 4 CPUs, 4 GiB), firewall, website, link of scope `admin`, `web` with one pod on each worker, asked 10 times a second through `m4` |
| Pod limits | `cpu.max` `5000 100000` (0.05 core), `cpu.weight` 2, `memory.max` 64 MiB. The proxy and DNS containers have no limit |
| Expectations | [diagnose/EXPECTED.md](../../helpers/VLINK-005/diagnose/EXPECTED.md), committed (`630d5cf2`) before the first dispatch, not changed since |
| Raw results | [assets/VLINK-005/diagnose/](assets/VLINK-005/diagnose/): [summary.txt](assets/VLINK-005/diagnose/summary.txt), results.json, every request, journals of the five machines, proxy and DNS logs, the pods' counters once a second, load, `nca app pods` once a second |

### Conflicts and readings

1. **The app's size.** The rules for runner checks say to give a pod 1 core for a traffic check; this task says to
   keep the first check's app as it was. Kept (0.05 core), and its throttling counters recorded.
2. **"Which pod answered when the app says so"**: both pods answer `ok 1`. The client adds a header `X-Req: <n>`,
   and a packet capture on `m4` and `m5` shows which pod each request went to.
3. **`nca pods`** does not exist; `nca app pods web` was recorded.

### Tester's reading, sentence by sentence (R1)

| Sentence | Observed | What was seen |
|---|---|---|
| "at most 35 s after it answers normally again" | true | **15.647 s** (normal again 23:10:11.144 UTC, answer from `m1`) |
| "`nca link list` named each reason" | true | `500`: 12 of 12 listings `failing`, `platform.test answered 500 Internal Server Error`. `401`: 11 of 12 `refused this cluster's key (401)`; the one 5 s after the switch still named the 500 (the first call to meet the 401 came at +11 s). From 35 s after each switch: 9 of 9 and 9 of 9 |
| "the link has the same ID and scope" | true | `link_cd37ef7cf7e0`, `admin`, `connected` before and after; one key SHA-256 on all 65,388 calls since setup |
| "no request to the app failed" | true | **0 of 2,872** from 23:06:06.553 to 23:10:53.806; p50 1.6 ms, p99 5.0 ms, max 7.5 ms; 1,436 to each pod |

The cluster called 8 times after the switch to `500`, at +1, 3, 7, 15, 31, 56, 81 and 106 s, and 5 times in the
`401` period, at +11, 36, 61, 86 and 111 s. `m1` led and called throughout; no leader changed.

**Baseline**, no fault, 23:01:46.758 to 23:05:46.758: **0 of 2,400 failed**, p50 2.1 ms, p99 6.7 ms, max 12.5 ms.
**Rehearsal** (R0): 0 of 1,584 failed.

| While it ran (R1) | Baseline | Scenario (4) |
|---|---|---|
| Runner load1 once a second, mean / max | 1.74 / 2.33 | 0.57 / 1.81 |
| Runner CPU busy | 40.5 % | 7.9 % |
| Throttled periods, pod on `m4` / on `m5` | 0 / 1 (under 1 ms) | 0 / 0 |
| Listen queue drops in either pod | 0 | 0 |
| WARN or ERROR lines of `nca`, five journals | 0 | 0 |

A connected link with a `GET /v3/apps` always waiting is not idle: in the baseline the cluster made 232 calls a
second and carried out 116 requests a second (by design: an answer with requests is followed by the next call at
once). While the website answers `500` or `401` that stops. So the first check's failures, 58 s into the `500`
period, happened with the link making one call every 25 s.

### No request failed: what that shows and what it does not

It shows that on a quiet 4-CPU runner, with the product code that ships, every sentence of scenario (4) held. It
does **not** show what caused the first check's 12 failures, that load caused them, or that they cannot happen
again: this is one run of under five minutes, on another host, with a commit whose link loop has changed since
`8a44782f` (PR #634; the proxy and `machine/reach.rs` have not). The first check had four episodes of requests
over 990 ms in 102 minutes, two of them in periods with no fault.

### The first check's own data, read again

Read from [assets/VLINK-005/full](assets/VLINK-005/full/) with [diagnose/reread.py](../../helpers/VLINK-005/diagnose/reread.py); no
cluster was run for it.

- From 17:53:42.869 to 17:53:46.469, every request over 990 ms has an **odd** number (18 of them): 12 timed out at
  2 s (sent 17:53:42.869 to 45.270), then 6 were answered after 1,003 to 1,033 ms. The even ones between them were
  answered. With two pods taken in turn, this points at **one of the two pods**; which one, the data does not say.
- At 17:53:42.969 to 43.218 the answered requests took up to 286 ms and the client itself sent up to 49 ms late:
  which suggests the laptop as a whole stalled for a moment.
- The link's only call nearby was the ordinary one 56.04 s into the `500` period. R1 made the same call at
  56.03 s with no effect.
- The first check's journals were kept filtered (`link|leader|election|vote|term|Started|Stopp|audit`). The filter
  drops the ingress's "the machine does not answer over the overlay" lines, so they neither show nor rule out that.

**Tester's inference, not observed in any run.** The ingress opens a new connection to a pod for every request
(R1: in `m4`'s capture, 2,887 connections to each pod for 2,887 requests, none carrying two; the pod answers `Connection: close`). A connection
attempt that gets no answer ends at the ingress's 1 s dial timeout and goes to the other pod, which gives the
answers at about 1,003 ms. So the 12 requests that hung for 2 s had probably connected to the pod and got no
response. A web server that stops being scheduled for a few seconds looks like that: its kernel keeps accepting
connections until the listen queue is full (BusyBox `httpd` asks for a backlog of 9 in its public source), then
stops, and the dial timeout takes over. 12 is near that queue's size, not equal to it. A pod with 0.05 core and
`cpu.weight` 2 on a loaded laptop could be left waiting like this, but nothing measured it. If it happens again
under this harness, the pod's listen drops, its throttling counters and the capture would show it.

### What the harness did, and what was not covered

- 2 of 5 dispatches. R0 tried the recorders with the code of scenario (4) and the website answering normally
  throughout; the harness was not changed between R0 and R1.
- Both captures: 0 packets dropped. The last request of each run has no packet in the capture, which was stopped
  just after it. `docker events` recorded nothing: no container of the workers changed during the run.
- The assets hold 20 s of `m4`'s capture, from 50 to 70 s into the `500` period
  (`cap-m4-500-plus-50-to-70s.pcap.gz`), and the website's calls slimmed (`calls-slim.jsonl.gz`); the full
  captures and calls are in R1's artifact.
- Not covered: scenarios (1), (2), (3), (5) and the control; a loaded host; an app with a larger CPU limit.

```bash
gh workflow run record.yml --ref check/VLINK-005-diagnose -f record=VLINK-005 -f ref=check/VLINK-005-diagnose \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-005/diagnose/runner.sh diagnose "$RECORD_OUT"'
```

## On the commit that ships

2026-12-23, `release/1.2.5` at `982a4fc9`, on GitHub-hosted runners through the `record` workflow. All five
scenarios ran once on one cluster, and the control once on another. A check of a new commit: it uses no attempt.

| Run | What | URL |
|---|---|---|
| Rehearsal | no scenario, one restart of `m1` to try the harness | https://github.com/nabedra/container-apps/actions/runs/51274686308 |
| Check | scenarios 1 to 5 | https://github.com/nabedra/container-apps/actions/runs/51277433111 |
| Control | scenario 3 on the build of `control.patch` | https://github.com/nabedra/container-apps/actions/runs/51277526030 |

| | |
|---|---|
| Product | the runs built `b96fc423`, which differs from `982a4fc9` in `docs/` only. Release binary SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, 38,835,608 bytes, `nca 1.2.5`: the shipping binary |
| Control | the same plus [control.patch](../../helpers/VLINK-005/control.patch) (applied with an offset, unchanged), SHA-256 `6a060be479d656178e7aff61ac0e792b86e84b95ef0cad9d63344a32aa95e747` |
| Runners | Ubuntu 26.04.1, 4 CPUs, Docker 29.4.2. Check: kernel `7.0.0-1021-aws`, 15,700 MiB, 07:47:32 to 08:08:48 UTC. Control: kernel `7.0.0-1024-azure`, 15,982 MiB, 07:48:48 to 08:13:36 |
| Expectations | [final/EXPECTED.md](../../helpers/VLINK-005/final/EXPECTED.md), committed (`b96fc423`) before the first dispatch, not changed since |
| Raw results | [assets/VLINK-005/final/](assets/VLINK-005/final/): `full/` and `control/`. The whole packet captures are in the runs' artifacts only |

### Changes to the committed check, and texts that differ

`check.py`, its bounds, its app and the control patch are unchanged. What differs, all fixed before the run:

1. It ran on a runner: a `quiet` that returns at once, `/mnt/c` and `bc` were added.
2. The runner's firmware was hidden in all five machines, at every boot, so that they are on no cloud. Every
   daemon logged "names no supported cloud" and no line names `169.254`.
3. The request client is the one of the diagnosis run (same rate, timeout, pool and failure rule; adds `X-Req`,
   port, connect time and step), with that run's recorders. [final/check.py](../../helpers/VLINK-005/final/check.py)
   imports the committed `check.py` and replaces only the client's start and stop.
4. The secret search removes a file with a hit (no hit in either run).

Readings as before: the specification says pauses of at most 30 s and the pass criteria 31 s (judged at 31; all
were at most 25.002 s); "restarted at once" is the three machines; "no request to the app failed" is as written.

### Tester's reading, sentence by sentence

| # | Sentence | Observed | What was seen | First check |
|---|---|---|---|---|
| S | 3 controllers, 2 workers, the firewall; a `GET /v3/apps` waiting at all times; the app asked 10 times a second from inside | true | 11,822 requests in 1,182 s through the ingress of `m4`; the website answered at once | same |
| 1 | `kill -9` of the daemon that calls: the next answer at most 15 s later | true | **2.458 s** (longest gap 2.409 s). `m1`, the leader and caller, was killed; systemd started it again and it led again 2.2 s after the kill. **No other controller took over** | 3.86 s |
| 2 | that machine loses its network, nothing closed: at most 15 s | true | **4.135 s** (longest gap 4.100 s). `m2` led 3.5 s after the cut and answered | 4.32 s |
| 3a | website stopped for 10 minutes: at most 35 s after it is back | true | stopped 600.0 s; **6.075 s** | 6.05 s |
| 3b | pauses of 1 s to 31 s while it was down | true | 28 refused attempts, none accepted, all by `m2`: the first 0.005 s after the stop, then 1.0, 2.0, 4.0, 8.0, 16.0 s and 23 times 25.0 s (the last ends in the accepted one). Largest 25.002 s | 1.0 to 25.0 s |
| 4a | `500` then `401`, 2 minutes each: at most 35 s after it answers normally | true | **15.704 s** | 14.81 s |
| 4b | `nca link list` named each reason | true | `500`: 12 of 12 listings `failing`, `platform.test answered 500 Internal Server Error`. `401`: 11 of 12 `refused this cluster's key (401). The cluster keeps trying, ...`; the one 5 s after the switch still named the 500 | same |
| 5 | three controllers restarted at once: at most 60 s after the last one started | true | **2.634 s** after the last container started (2.929 s after the command; longest gap 2.914 s). The daemons stopped cleanly and `m2` led at 08:07:48.2 | 3.52 s |
| A1 | after each, the link has the same ID and scope | true | `link_f8943e4afd00`, `admin`, `connected` after each. One key (one SHA-256) on all 66,211 calls; the code on the two `check` calls and the first link call only | same |
| A2 | after each, no request to the app failed | **true** | (1) 0 of 675, (2) 0 of 804, (3) 0 of 6,346, (4) 0 of 2,820, (5) 0 of 448; whole run **0 of 11,822**, p50 1.4 ms, p99 5.0 ms, max 9.0 ms | false in (4): 12 of 2,786 |
| C | a build that stops trying after 10 attempts fails (3) | true | see below | same |

**Control.** 10 refused attempts, at 0, 1, 3, 7, 15, 31, 56, 81, 106 and 131 s after the stop, all by `m1`, and none
in the remaining 469 s or after the website came back. No answer within 150 s of its start. `nca link list` showed
`failing` (`Connection refused`) in all ten listings and still afterwards. The app: 0 of 7,699 failed in the
scenario, 0 of 8,150 in the run.

### What was recorded to explain a failure

No request failed, so there was none to explain. Over the check: runner load1 mean 0.51, max 1.95 (each scenario's
gate passed without waiting); the pod on `m4` was throttled in 1 of 4,463 CFS periods, the pod on `m5` in 0 of
4,269; no listen drops; `nca` warnings only on `m1` and `m2`, in the minutes of scenario 2 (07:50, 07:51) and
scenario 5 (08:07). The limits were read about 2 s after the deploy: the pod on `m5` had `cpu.max 5000 100000`, the
pod on `m4` still `max 100000` (the product sets the cap when a pod is ready, `daemon/src/docker.rs`, so the read
came before it); its period counter rose from then on as on `m5`, so the cap held in the scenarios. In the
rehearsal and the control both pods read `5000 100000`.

This does not show what caused the first check's 12 failures. That was a laptop with a load of 25 to 50 around the
run; these runners were nearly idle.

### Not covered

A platform that hangs rather than refuses; a takeover after `kill -9` with the killed daemon staying down; a loaded
host; an app with a larger CPU limit; more than one link; a real network or virtual machines; arm64.

```bash
gh workflow run record.yml --ref final/VLINK-005 -f record=VLINK-005 -f ref=final/VLINK-005 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-005/final/runner.sh <check|control> "$RECORD_OUT"'
```
