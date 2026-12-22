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
