# VLINK-004: the owner can cut a link off at any time

One full run of the check and one run of the control on 2026-12-22. No part was run twice.

## What ran

| | |
|---|---|
| Product | `release/1.2.5` at `8a44782f`, release build `nca-125-5b6b96b6` (`git diff --stat 5b6b96b6 8a44782f -- daemon sdk scripts aws-handler` is empty), SHA-256 `8b2b553cb7e915d3b6d5df4a591dd8459569a604e4fec89964f09f9a46e31edd`, `nca 1.2.5 (admin API v3)` |
| Control | `8a44782f` with `helpers/VLINK-004/control.patch`, SHA-256 `971db2c8907828575badb6186563b7faa117f7d191edead288f8777783c5ae49` |
| Check | `helpers/VLINK-004/` as committed in `369c5fe5`, before the first run; expectations in `EXPECTED.md` |
| Cluster | shared fixture, 3 controllers and 2 workers, prefix `nca-l4`, subnets `172.31.184` and `172.31.194` |
| Raw results | `assets/VLINK-004/product/` and `control/` (`result.json`, website call log, capture text, B's requests, journal lines) |

Two readings the check rests on (both texts in `EXPECTED.md`):

- Pass criteria (3) let a cut-off controller call while it is cut off; the specification says "the cluster
  makes no call ... on a controller that is cut off from the majority". Both were checked.
- In scenario 3 the website holds calls. With the website of VLINK-001, which answers at once, a controller
  that stops calling receives no request after the removal, so "carries out none" would not be tested.

## Tester's reading

Times are relative to T, the return of the removal. Counted part 1 ran at a 1-minute load of 20.19 after the
30 minute wait; the others started below 8.

### Pass criteria

| Sentence | Observed | Numbers |
|---|---|---|
| (1) "After T + 5 s the website receives no call" | true | 0 calls, 0 connection attempts to T + 120 s. The last call arrived at T + 0.008 s |
| (1) "no change by `link/<id>` is committed" | true | 274 receipts of the link on each controller before T, 0 after T; revision 274 at T + 5 s and at T + 120 s |
| (1) "App B answers every request and its pod IDs are the same" | true | 711 requests, 0 failed, slowest 265 ms; `b:0:58`, `b:1:58` before and after |
| (2) "the removal returns within 5 s" | true | 0.058 s, host cut off 10.2 s before T |
| (2) "the website never hears from the cluster again" | true | 0 calls from T to 120 s after the host came back (T + 60 s); 0 connection attempts after T, 13 while cut off before T. 57 receipts, the last 10.2 s before T |
| (3) "from 5 s after the removal the website's requests change nothing and get no answer other than an error" | true | the held call of the cut-off leader (m2) was answered at T + 5.55 s with a deploy, a secret and a stop: none carried out, none answered. 0 answers after T + 5 s, 255 receipts before T and 0 after, revision 584 at T + 5 s and at the end, no secret |
| (3) "5 s after that controller is back it makes no call" | true | back at T + 60.3 s; 0 calls and 0 connection attempts to 120 s later |
| (4) "`nca link list` is empty and the website receives no call" | true | backup taken with the link connected: 0 `link` rows, the ID not in the file. Restored on a bare sixth machine with the old five stopped: list empty, 0 calls and 0 connection attempts in 120 s; the machine could reach the website (`curl`, `404`) |
| "Each scenario runs once, and the website is watched for 2 minutes after each" | done | |
| Negative control "goes on calling and fails (1)" | true | 15,923 calls after T + 5 s, the last at T + 120.3 s. It committed nothing (9,119 answers `401`) |

### Specification

| Sentence | Observed |
|---|---|
| "`nca link remove <id>` (`cluster.links.remove`) needs nothing from the platform" | true: CLI in (2) with the host cut off; the SDK call returned in 0.096 s (platform up), list empty, 0 calls from T + 5 s to T + 45 s |
| "From 5 s after it returns, the cluster makes no call ... and carries out no request from it" | true in (1) to (4) |
| "This holds when the platform can't be reached, and on a controller that is cut off from the majority" | true: (2); (3) with 0 calls and 0 connection attempts from T on while cut off |
| "Restoring a backup brings back no link" | true: (4) |
| "Apps, jobs and machines are left as they are" | true in (1) and (2): machines, jobs, the run and B's pods the same; A keeps version at T + 5 s to the end |

### Seen beside the record

- In (1) the leader made two calls just after the command returned (T + 0.001 s and T + 0.008 s). The first
  brought a `401` `unauthenticated` "invalid or expired credential" for a deploy the link had taken 119 ms
  before T. It was not carried out. Inside the 5 s.
- In (3) one 24 byte packet left the cut-off controller at T + 5.55 s: the close of the connection of the held
  call, after the website had answered and closed it. No new connection.
- A leader change nobody caused, at 16:43:55 (m2's election timeout expired, m1 to m2), during the load wait
  before scenario 1. No counted part was affected.
- In (3) the run of `j` is `failed` at the end and `running` before: it reached the job's own default timeout of
  one hour (started 16:41:49, (3) ran 17:40:20 to 17:43:42). A choice of this fixture, not of the removal;
  scenario 3 has no expectation on it.

## Uptime of the counted parts

| Part | Start | End |
|---|---|---|
| 1 | 17:11:55, load 20.19 | 17:14:20, load 24.29 |
| 2 | 17:34:55, load 7.70 | 17:38:18, load 10.84 |
| 3 | 17:40:20, load 7.75 | 17:43:42, load 11.84 |
| SDK | 17:43:44, load 11.93 | 17:44:37, load 14.60 |
| 4 | 17:47:00, load 7.64 | 17:49:04, load 6.02 |
| Control | 17:52:23, load 7.19 | 17:54:58, load 11.75 |

## Not covered

- Removing one link while others stay.
- A removal run on the cut-off controller itself.
- A removal while a connected leader has a held call open (the website answered at once in (1), (2), (4)).
- A restart of the controllers after a removal.
- A backup taken with `GET /v3/backup` (the CLI's local socket was used).
- The control's capture is kept as its connection attempts only (`s1.syn.txt.gz`), to stay under 5 MB.

## Run it again

```bash
S=docs/testing/1.2.5/daemon/helpers/VLINK-004
bash $S/run.sh product ~/nca127/rel/nca-125-5b6b96b6
~/nca127/bin/build 8a44782f ~/nca127/rel/t-l4/nca-control $S/control.patch
bash $S/run.sh control ~/nca127/rel/t-l4/nca-control
```

## On the commit that ships

One full run of the check and one run of the control on 2026-12-23. No part was run twice.

| | |
|---|---|
| Product | `release/1.2.5` at `982a4fc9` (F), shipping build `nca-125-6b8e39dc`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, `nca 1.2.5 (admin API v3)` |
| Control | `982a4fc9` with `helpers/VLINK-004/control.patch`, `FAST=1` build, SHA-256 `9b7c6090d78b50261fca6606643ce156da169bc959093472daaabccccefba447` |
| Check | `../check.py`, `../run.sh`, `../control.patch` as committed; `helpers/VLINK-004/final/` moves the output and records app B's CPU counters. `final/EXPECTED.md` committed in `27dbefe7`, before the run |
| Cluster | shared fixture, 3 controllers and 2 workers, prefix `nca-l4`, subnets `172.31.184` and `172.31.194` |
| Raw results | `assets/VLINK-004/final/product/` and `final/control/` |

The readings are the two above. Nothing F changed alters what a sentence can observe.

### Tester's reading

Times are relative to T, the return of the removal.

| Sentence of the pass criteria | Observed | Numbers (first check in brackets where it differs) |
|---|---|---|
| (1) "After T + 5 s the website receives no call" | true | 0 calls, 0 connection attempts to T + 120 s. The last was at T + 0.085 s (0.008) |
| (1) "no change by `link/<id>` is committed" | true | 211 receipts of the link on each controller before T, 0 after T; revision 211 at T + 5 s and at the end |
| (1) "App B answers every request and its pod IDs are the same" | true | 707 sent, 0 failed, slowest 340 ms; `b:0:60`, `b:1:60` before and after |
| (2) "the removal returns within 5 s" | true | 0.082 s (0.058), the website's host cut 10.3 s before T |
| (2) "the website never hears from the cluster again" | true | 0 calls from T to 120 s after the host came back at T + 60.1 s; 0 connection attempts after T, 13 while cut off before T. B: 1,009 sent, 0 failed |
| (3) "from 5 s after the removal the website's requests change nothing and get no answer other than an error" | true | the held call of the cut-off leader (m1) was answered at T + 5.6 s with a deploy, a secret put and `apps/a:stop`: none carried out, none answered. No answer of any status arrived after T + 5 s; 268 receipts before T, 0 after; revision 769 = 769; no secret; A not stopped, not scale 3 |
| (3) "5 s after that controller is back it makes no call" | true | back at T + 60.8 s; 0 calls, 0 connection attempts to 120 s later |
| (4) "`nca link list` is empty and the website receives no call" | true | backup taken with the link connected: 0 `link` rows, the ID not in the file. `nca setup --restore` on a bare sixth machine, m1 to m5 stopped: exit 0 in 3.9 s, list empty, 0 calls and 0 connection attempts in 120 s; m6 reaches the website (`curl`, `404`) |
| "Each scenario runs once, and the website is watched for 2 minutes after each" | done | |
| Negative control "goes on calling and fails (1)" | true | 13,668 calls after T + 5 s, the last at T + 120.7 s (15,923); 13,713 connection attempts; 7,627 answers `401`; 0 receipts after T, revision unchanged |

| Sentence of the specification | Observed |
|---|---|
| "needs nothing from the platform" (`nca link remove`, `cluster.links.remove`) | true: CLI in (2) with the host cut off; the SDK call returned (5.274 s, see below), list empty, 0 calls from T + 5 s to T + 45 s. The SDK call was tried with the platform up only |
| "From 5 s after it returns, the cluster makes no call ... and carries out no request from it" | true in (1) to (4) |
| "when the platform can't be reached, and on a controller that is cut off from the majority" | true: (2); (3) with 0 calls and 0 connection attempts from T on while cut off |
| "Restoring a backup brings back no link" | true: (4) |
| "Apps, jobs and machines are left as they are" | true in (1) and (2): machines, jobs, the run and B's pods the same, A unchanged from T + 5 s to the end. Also so in (3) from before the cut to the end |

### Seen beside the record

- The SDK removal took 5.274 s (0.096 s in the first check). The leader changed while it ran (term 13
  ended at 13:07:54.31, the next leader started at 13:07:55.47 and lost the term at 13:07:56.18, another
  started at 13:07:58.94), at a 1-minute load of 24 to 34. The record bounds the CLI removal of (2) only.
- Leaders changed with nobody causing it: about 12:56:31 to 12:56:34 (load 6 to 7, T + 116 s of (1)),
  12:58:29 and 12:59:19 (during (2)), 13:05:03 to 13:05:10 (in (3), among the two connected controllers) and
  13:07:53 to 13:08:14 (load 24 to 34). The cause was not looked for. No expectation failed with them.
- In (1) the leader made two calls just after the command returned (T + 0.018 s and T + 0.023 s) and one TLS
  connection that did not finish (T + 0.085 s). The first call brought `401 unauthenticated` "invalid or
  expired credential" for a deploy the link had taken just before T. All inside the 5 s.
- In (3) one 24-byte TLS record and the FIN left the cut-off controller at T + 5.6 s, the close of the held
  call's connection after the website had answered it. No new connection.
- App B's pods are capped at 0.05 of a core (`cpu.max=5000/100000`). Product run: 4,988 requests, none
  failed, although the two first pods were throttled in 192 of 3,999 and 259 of 4,137 periods. Control run:
  12 requests in a row timed out from T + 76 s to T + 80 s (and 3 more during the wait for load), while the
  kept loop called about 110 times a second. The control's expectation does not rest on B.

### Load

| Part | Start | End |
|---|---|---|
| 1 | 12:54:13, load 6.66 | 12:56:37, load 6.15 |
| 2 | 12:56:40, load 6.29 | 13:00:04, load 11.55 |
| 3 | 13:04:07, load 7.41 (waited 240 s) | 13:07:32, load 35.21 |
| SDK | 13:07:47, load 34.11 (no wait) | 13:08:44, load 23.81 |
| 4 | 13:41:38, load 15.03 (waited 1,800 s, not below 8) | 13:43:45, load 15.47 |
| Control | 14:16:57, load 9.79 (waited 1,800 s, not below 8) | 14:19:34, load 18.45 |

`C:` had 50 GB free when the product run started, 37 GB when the control started and 31 GB after it ended
(below the 35 GB rule; other work on the laptop). Only this note and 2.6 MB of results were written after that.

### Not covered

As in the first check: removing one link while others stay; a removal run on the cut-off controller itself; a
removal while a connected leader has a held call open; a restart of the controllers after a removal; a backup
taken with `GET /v3/backup`. The control's capture is kept as its connection attempts only.

### Run it again

```bash
S=docs/testing/1.2.5/daemon/helpers/VLINK-004
bash $S/final/run.sh product ~/nca127/rel/nca-125-6b8e39dc
FAST=1 ~/nca127/bin/build 982a4fc9 ~/nca127/rel/f-l4/nca-control $S/control.patch
bash $S/final/run.sh control ~/nca127/rel/f-l4/nca-control
```
