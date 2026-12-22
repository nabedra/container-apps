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
