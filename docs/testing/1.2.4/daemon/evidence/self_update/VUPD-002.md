# VUPD-002: a cluster finds and installs a new release by itself

First check of the record. Record: `rubrics/self_update.csv`. Expectations: `helpers/VUPD-002/EXPECTED.md`,
committed in `d58739c3` (00:21 on 2026-12-22) before the first run (00:38) and unchanged since.

## How this evidence was produced

Two testers. The first wrote the expectations and scripts, made the builds and started the four run scripts.
Its session ended before it wrote any evidence. The scripts ran detached and all four finished with `exit 0`
(run logs in `assets/VUPD-002/run-logs/`). The second tester took over. The task said no run had produced
evidence yet; in fact the outputs were complete. They are used here as the record's one run, and nothing was
run a second time. Before using them the second tester checked: the scripts are the committed ones (clean
`git status`, file times before the commit); builds match their patches and `SHA256SUMS`; the three release
signatures verify with the test key; the binary each cluster installed has the expected SHA-256; no
`nca-u2*` container, network, volume or image was left. No script, expectation or result was changed.

## What ran

| Item | Value |
|---|---|
| Product | `release/1.2.4` at `12af2d56` |
| Part 1 binary, as shipped | `rel/nca-12af2d56`, SHA-256 `6ba54ef68f5c433d6ab952a57ed2867e584afde9163713dc26b5cbfd494565a7` |
| A (1.2.4) | `A60` `c3362f5afce9227134f5fb569431b6a4959320ccee2928629046991095a5c2a7` |
| B (1.2.5) | `B60` `bebae5bccb07ac2b32a981b98a326e49512f3c41e0c7f2496a3e8848168ef02d` |
| C (1.2.6) | `C60` `01e013e619935296c4ca1ea8986309f6be1988e9d23a1cb3508b1eb0ca153b1a` |
| Control (A) | `A60-noperiodic` `8f85462c03204d82d7c135e754b6421cea25321e609a5102ce68fb1a9b82e6d9` |

A, B, C and the control carry the test key and `CHECK_INTERVAL` = 60 s (`interval60.patch`; the control has
`noperiodic60.patch`). All times are UTC on 2026-12-22.

| Script | Cluster | From, to | 1-minute load (start, end) |
|---|---|---|---|
| `part1.sh` | pairs `nca-u2`/`u2b`, `u2c`/`u2d` | 00:38:26 to 00:42:47 | 7.93, 21.95 |
| `main.sh` | `nca-u2`, 3 controllers | 00:56:13 to 01:06:23 | 5.50, 4.70 |
| `control.sh` | `nca-u2c`, 3 controllers | 00:56:16 to 01:07:34 | 5.21, 9.69 |
| `outage.sh` | `nca-u2b`, 3 controllers | 01:06:37 to 01:21:58 | 4.69, 4.75 |

`main.sh` and `control.sh` ran at the same time, and `outage.sh` started while the control was still running.
Part 1 overlapped the four release builds. The load beside each step is in each part's `marks.jsonl`.

## Tester's reading

`analyze.py` prints the numbers below (`assets/VUPD-002/analysis.txt`).

| Sentence of the pass criteria | Observed | Numbers |
|---|---|---|
| E1. Fresh cluster of 3, build as shipped: daily update on, default source, next check at most 24 h after creation | true | 3 machines active on 1.2.4; `automatic` true; source `https://github.com/nabedra/container-apps/releases/latest/download`; created 00:40:20.294, next check 12:02:27.933, 40,927.6 s later. The three 1-machine clusters: 86,399.6 s, 57,022.2 s, 20,269.1 s |
| E2. Two clusters created in the same minute, next checks more than 10 minutes apart in one of three pairs | true | Pair 1 does not count: created 97.7 s apart (its next checks were 683.8 min apart). Pair 2: created 0.5 s apart, next checks 16:32:47 and 06:20:13, 612.6 min apart. No third pair was made |
| E3. B installed on all 3 within 10 minutes, no API call after the cluster is created | true | 16.1 s after the publish; `update.started` +4.8 s, `update.finished` +12.6 s, one of each |
| E4. C installed the same way | true | 49.9 s after the publish; started +33.2 s, finished +48.7 s; then every machine 1.2.6, `idle`, no target |
| E5. One `release.json` request per interval, within 10 s of the named time | true | 7 named times (6 intervals), 1 request each, none besides; request minus named time 0.154 to 0.729 s; named times 60.000 s apart; 431 status reads, 0 failed; all results `up_to_date`. The 5 scheduled requests of the outage cluster: 0.635 to 0.661 s |
| E6. Source stopped for 3 intervals: status shows failure and next check, nothing changes | true | Stopped 187 s. Checks at 01:11:24, 01:12:22, 01:13:22: `unreachable` (`the source could not be read: connect to 172.31.212.40:8443 timed out`, then `No route to host (os error 113)`), next check 54.4, 56.3, 56.3 s later; `idle`, no target; SHA-256 and PIDs of all 3 unchanged |
| E7. The first check after the source returns installs the release | true | Listening again 01:13:36.080; first request 43.0 s later (0.636 s after the named time); `update.started` 0.09 s after it; all 3 on 1.2.5 60.5 s after the return; no `start` call |
| E8. After `Updates(automatic=False)`: not installed for 5 intervals, no request | true | 330 s from the publish of 1.2.6; 0 requests of any path; SHA-256 and PIDs unchanged; 331 status reads all `automatic` false, `next_check` null, 1.2.5 |
| E9. `cluster.updates.start()` then installs it | true | Answered `updating`, target 1.2.6; all 3 on 1.2.6 7.2 s after the call |
| E10. Control: without the periodic check, B is not installed within 10 minutes | true | 601 s after the publish all 3 still ran A (327 polls); 0 `release.json` requests; `last_check` null. One `start` then installed B in 20.0 s |

## Readings

- Those of the orchestrator are in `EXPECTED.md`. The main one: the record asks both for B as built for
  VUPD-001 and for B to install C by itself, which a B checking once a day cannot do, so A, B and C all carry
  the 60 s constant.
- "No API call after the cluster is created": the cluster counts as created when the fixture's `up` ends. `up`
  deploys `Updates(source=...)` to point the cluster at the local source and reads the status once. From there
  to the end of the C window `main.sh` only runs `docker exec` (`sha256sum`, `systemctl`) and publishes files.
  The daemon writes no audit line for `POST /v3/update:start` or for this deploy, so the journals cannot show
  this; the script does, and so do the request times (00:57:04.600, 0.47 s after the time the status named at
  00:56; 00:58:04.724, 0.60 s after the next 60 s slot, which no status read named).

## Where the behaviour is

`daemon/src/update/cluster.rs` at `12af2d56`: `CHECK_INTERVAL` (line 24, 24 h); `next_check` (lines 36 to 43)
takes the time of day from a SHA-256 of the cluster id, so the first check is at most one interval after its
base; `UpdateTask::schedule` (from line 125) returns early when `automatic` is false.

## Not covered

- No cluster was watched for a real day. Daily behaviour rests on the 60 s build and on the `next_check` the
  shipped build shows.
- The shipped build never asked the default source: every next check was hours away.
- "Cannot be reached" was one case, a stopped source container. TLS failures and HTTP errors were not tried.
- Only controllers (no workers), and `nca update status` was not captured while a check was failing.

## How to run it again

From the clone, with the test key in `~/nca127/keys`:

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-002
for b in A60 B60 C60 A60-noperiodic; do bash $H/releases.sh build $b; done
bash $H/releases.sh sign
bash $H/part1.sh && bash $H/main.sh && bash $H/outage.sh && bash $H/control.sh
python3 -I $H/analyze.py all .run/results
```

To check the committed results instead: copy `assets/VUPD-002` to an empty directory, `gunzip -r` it, and run
`analyze.py all` on the copy.
