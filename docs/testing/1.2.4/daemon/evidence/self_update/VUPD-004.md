# VUPD-004: a machine whose new version does not start goes back to the old one

## What ran

- Product: `release/1.2.4` at `12af2d56`, release builds with the check's test key.
  `A` (1.2.4) `f5da1da1…6363ad`, `B` (1.2.5) `fd6d3c8a…a300e`, control `A-noguard` `f2ded9e5…9ba3b5`
  (all five in `assets/VUPD-004/binaries.sha256`).
- One run of the four scenarios and one of the control, 2026-12-22, 00:38 to 01:25 UTC, each on a
  fresh cluster of 3 controllers (m1 to m3, leader m1) and 2 workers (m4, m5), `--manual`, app `web`
  with 4 pods behind `web.test`.
- Route client: 20 requests a second to the ingress on m1. Pod-address client: 20 a second to a
  `web` pod not on the failing machine. Deploy client: every 5 s, 5 apps, to `172.31.204.11:7400`
  (m1, the leader at the start, never the failing machine).
- Expectations, `run.sh` and `noguard.patch` were committed before the first run (`f2a0e76a`,
  00:22 UTC) and did not change. The session of the tester who started the runs ended before any
  evidence was written. All five runs had finished, so a second tester read them; nothing was run
  again.

Load average at the start and the end of each run's counted part:

| Run | Start | End |
| --- | --- | --- |
| (1) | 00:44:36, 6.81 | 00:49:04, 11.31 |
| (2) | 00:52:18, 6.96 | 00:56:39, 5.71 |
| (3) | 01:05:25, 7.11 | 01:11:55, 8.01 |
| (4) | 01:14:20, 6.34 | 01:18:42, 3.26 |
| control | 01:20:47, 2.53 | 01:25:16, 2.02 |

## Tester's reading

Times are seconds after `update.started`.

### Requests and deploys (all four scenarios)

| Run | Route: sent, failed, slowest | Pod address: sent, failed, slowest | Deploys: sent, failed, slowest call | Not Ready |
| --- | --- | --- | --- | --- |
| (1) | 7419, 0, 1080 ms | 7411, 0, 753 ms | 74, 0, 2616 ms | 0 |
| (2) | 7309, 0, 278 ms | 7302, 0, 313 ms | 73, 0, 90 ms | 12 |
| (3) | 16000, 0, 1006 ms | 15979, 0, 643 ms | 160, 0, 1900 ms | 0 |
| (4) | 6048, 0, 79 ms | 6043, 0, 99 ms | 61, 0, 450 ms | 0 |

- "zero failed requests": observed true.
- "every deploy succeeds within 10 s": observed true for the call, as `EXPECTED.md` fixed it. In (2)
  12 of the 73 deploys (apps `rolling-1` to `rolling-4`, sent from -8.6 to 56.4) were not Ready when
  the next deploy of the same app replaced them 25 s later. All 38 sent after those were Ready.
  Whether the 12 would have been Ready within 60 s was not observed. The last of them was sent
  11 s before the silent machine was declared lost (67 s), and the control, where m2 is also silent,
  has 12 too (`rolling-0` to `rolling-4`). My inference is that a rollout waits for the old pod on a
  silent machine; I did not trace it in the code. `VUPD-001`, whose deploy
  client this is, also says "its pods become Ready"; this record's own words are "succeeds within
  10 s".

### (1) the new binary exits with status 1 (m2, first to move)

| Sentence | Observed |
| --- | --- |
| first machine back on A and active within 4 minutes | true: binary back between 7 and 8 s, `update.machine_failed` at 9.1 s; SHA-256 of A, `nca version` 1.2.4, unit active, `active` in `nca machines` |
| the other 4 never changed binary | true: inode, mtime, size and SHA-256 equal; one binary in every 1 s sample from -61 to 255 s |
| status `stopped`, names the machine and that the new version did not start | true: "machine 0000000000000002 could not be updated: nca 1.2.5 did not start: it exited 3 times, the last time with status 1; nca 1.2.4 was put back"; its row is `failed` |
| `update.machine_failed` and `update.stopped` arrived | true, both at 9.1 s, both naming m2 |

m2's daemon was away 6.98 s, then 0.75 s more (see "Seen besides").

### (2) the new daemon hangs (m2)

| Sentence | Observed |
| --- | --- |
| back on A and active within 4 minutes | true: binary back at 122 s, `update.machine_failed` at 123.1 s |
| the other 4 never changed binary | true, samples from -61 to 250 s |
| status `stopped`, names the machine and that the new version did not start | true under the reading fixed before the run: "nca 1.2.5 started but was not an active member of the cluster within 2 minutes; nca 1.2.4 was put back". The words "did not start" are not in it |
| the two events arrived | true, at 123.1 s |

m2's daemon was away 120.6 s. It was `suspect` from 8 s and `unreachable` from 68 s. Its `web` pod
was replaced on m5 (`web:1:57` to `web:1:394`); the old container ran until 123 s. No request failed.

### (3) a good release, the second controller cut off from the source (m3)

| Sentence | Observed |
| --- | --- |
| first controller stays on B, second on A, both active | true: m2 on B (updated at 3.5 s), m3 on A with inode and PID unchanged, m1, m4, m5 on A |
| status names the second and that the download failed | true: `stopped`, "machine 0000000000000003 could not be updated: the download of nca-linux-amd64 failed: the source could not be read: connect to 172.31.204.40:8443 timed out"; row `failed`; both events at 10.0 s |
| deploys succeed with both versions for 5 minutes | true: 314.3 s from `update.stopped` to removing the rule, 63 deploys, 63 succeeded and 63 Ready, slowest call 717 ms |
| after the rule is removed, `start` finishes on all 5 | true: started at 325.3 s, `update.finished` at 338.0 s; all 5 report 1.2.5 with the SHA-256 of B, `idle`, no target |

### (4) `/usr/local/bin` read-only on the first worker (m4)

Read-only bind mount; before `start`, `touch` in it failed and the daemon's mounts showed `ro`.

| Sentence | Observed |
| --- | --- |
| reported with a reason that names the file | true: "cannot write /usr/local/bin/.nca.new: Read-only file system (os error 30)" |
| the update stops | true: m2, m3, m1 updated (4.9, 6.7, 13.2 s), `update.machine_failed` and `update.stopped` at 14.2 s, m5 never changed (samples to 247 s) |
| the machine keeps running A | true: same inode, SHA-256 and main PID, no daemon stop |

### Control: A without the guard, scenario (1)

Observed true: 250 s after `start` m2 was still not active. The installed file was still the 17-byte
script, the unit `activating (auto-restart)` with 115 restarts, `nca machines` `unreachable`, no
`update.machine_failed`, status still `updating` with no reason. `nca-update-guard` had no journal
entry and no unit file. The guard's unit text and its error message are in `A` and absent from
`A-noguard`.

## Seen besides

- (1): after the guard put the old binary back, systemd's own scheduled restart started it 39 ms
  before the guard's `systemctl restart` stopped it, and it started a second time (0.75 s more).
  `go_back`, `daemon/src/update/machine.rs`, the `restart --no-block` at line 729. No sentence
  depends on it.
- The new binary was fetched only by the machines the status says moved or failed (access logs).

## Not covered

- A new version that runs but cannot reach the cluster for a network reason; only exit and hang.
- A later `start` after (1) or (2), and the daily check trying again. Only the `start` of (3).
- A failing new version on the leader, on a worker or on the second controller.
- A download that fails other than by dropped packets, and a binary that cannot be written other
  than by a read-only mount (a full disk, for one).
- A deploy client pointed at the failing controller.

## Harness notes

- `nca machines` has no "reachable" field, which `EXPECTED.md` names; `state` `active` and a
  `last_seen` equal to the newest were read instead.
- `analyze.py` was corrected after the runs, in what it prints only: a container with no `nca.alloc`
  label shifted its columns, it printed the missing field as `None`, and it now reads the compressed
  assets.
- The control binary compiled from about 01:00 to 01:05, during the warm-up of (3) and before its
  `start`. Other testers' clusters ran on the laptop throughout.

## Run again

On the test machine, with the shared releases in `~/nca127/rel/upd` and their test key, from the
clone and with `bash -l`:

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-004
bash docs/testing/1.2.4/daemon/helpers/shared/releases.sh build ~/nca127/rel/t-u4/A-noguard A $PWD/$H/noguard.patch
bash $H/run.sh releases
bash $H/run.sh 1 2 3 4 control
python3 -I $H/analyze.py docs/testing/1.2.4/daemon/evidence/self_update/assets/VUPD-004/s1   # or .run/results/s1
```

## On the commit that ships

### What ran

- Product: F, `release/1.2.5` at `982a4fc9`, as the releases of the update fixture: `A` (1.2.5) `3d4b1a35…0894bc`,
  `B` (1.2.6) `97f18e99…58e7a589`. Control `A-noguard` `cda40a87…c25cb217`, built here from A plus
  `noguard.patch` with `FAST=1` (all in `assets/VUPD-004/final/binaries.sha256`). The guard's error text is
  in `A` and not in `A-noguard`.
- `helpers/VUPD-004/final/` at `12f2a662`, committed before the run; `EXPECTED.md` there lists every change to
  the harness. No bound or count changed.
- One run of the four scenarios (2026-12-23, 11:53 to 12:40 UTC) and one of the control (12:40 to 12:47),
  each scenario on a fresh cluster. No rerun.

Laptop's 1-minute load. "At start" and "at end" are the counted part from the `start` call; "while clients
ran" covers the warm-up too.

| Run | At start | At end | While clients ran | Clusters up | Warm-up before `start` |
| --- | --- | --- | --- | --- | --- |
| (1) | 6.75 | 10.38 | 6.75 to 24.26 | 5 to 8 | 338 s |
| (2) | 6.59 | 6.94 | 4.38 to 11.60 | 4 to 7 | 55 s |
| (3) | 7.10 | 10.13 | 4.79 to 15.79 | 3 to 6 | 147 s |
| (4) | 7.98 | 3.39 | 2.61 to 22.35 | 2 to 4 | 509 s |
| control | 3.39 | 2.69 | 1.79 to 3.98 | 2 to 5 | 55 s |

Other testers' builds compiled throughout. The warm-ups are long where the script waited for a load below 8.
This tester's control build (4 min 9 s, ending 12:34:41) ran inside the warm-up of (4), before its `start`;
nothing failed there.

### Tester's reading

Times are seconds after `update.started`.

| Run | Route: sent, failed, slowest | Pod address: sent, failed, slowest | Deploys: sent, failed, slowest call | Not Ready |
| --- | --- | --- | --- | --- |
| (1) | 12003, **6**, 2004 ms | 11992, **18**, 2338 ms | 120, 0, 3918 ms | 0 |
| (2) | 6250, 0, 1006 ms | 6242, 0, 1030 ms | 63, 0, 590 ms | 12 |
| (3) | 11228, 0, 261 ms | 11220, 0, 218 ms | 113, 0, 1363 ms | 0 |
| (4) | 15298, 0, 322 ms | 15292, 0, 1020 ms | 153, 0, 1147 ms | 0 |

- **"zero failed requests": observed false in (1)**, true in (2), (3) and (4). The earlier check saw none
  anywhere. All 24 failures are in the warm-up, before any update had started; after `update.started` none of
  5245 route and 5244 pod-address requests failed in (1). `EXPECTED.md` counts the warm-up.
  - Pod address, 12 at 293.7 s before the start (load 13; the leader logged heartbeat timeouts to both
    followers in those seconds) and 6 at 137.5 s before (load 21.5; median answer 494 ms in those 6 s).
    11 and 3 of them were client timeouts at 2 s, the rest `200` after more than 2 s. The target, `web:2` on
    m3, is capped at 0.05 core and was the most throttled pod (97 of 648 periods after about a minute, against
    6 to 27 for the other three; 1057 of 5959 at the end, against 42 to 98). That it failed for lack of CPU
    is an inference.
  - Route, 6 timeouts in one second, 24.6 s before the start (load 9.0, 7 clusters). Every fourth request, so,
    with the pods taken in turn, one of the four; the other three answered in milliseconds. The pod-address target answered 60 of 60
    in that time (median 2.2 ms), so it was probably another pod. No daemon logged anything then. **Cause not
    known.**
- **"every deploy succeeds within 10 s": observed true** for the call (449 of 449, slowest 3918 ms). In (2),
  12 deploys (`rolling-0` to `rolling-4`) were not Ready when the next deploy of the same app replaced them,
  as before; the control, where m2 is also silent, has 13.

| | Sentence | Observed |
| --- | --- | --- |
| (1) | m2, first to move, back on A and active within 4 minutes | true: binary back at 7.1 s, `update.machine_failed` at 7.6 s; SHA-256 of A, `nca version` 1.2.5, unit active, `active` in `nca machines` |
| (1) | the other 4 never changed binary | true: inode, mtime, size and SHA-256 equal; one binary in every 1 s sample to 260 s |
| (1) | status `stopped`, names the machine and that the new version did not start | true: "machine 0000000000000002 could not be updated: nca 1.2.6 did not start: it exited 3 times, the last time with status 1; nca 1.2.5 was put back"; row `failed` |
| (1) | both events | true: `update.machine_failed` and `update.stopped` at 7.6 s, both naming m2 |
| (2) | back on A and active within 4 minutes | true: binary back at 123.0 s, event at 123.2 s |
| (2) | the other 4 never changed binary | true, samples to 255 s |
| (2) | status | true under the recorded reading: "nca 1.2.6 started but was not an active member of the cluster within 2 minutes; nca 1.2.5 was put back" (`daemon/src/update/machine.rs:714`); the words "did not start" are not in it |
| (2) | both events | true, at 123.2 s |
| (3) | first controller stays on B, second on A, both active | true: m2 on B (moved at 1.5 s), m3 on A with inode and PID unchanged; m1, m4, m5 on A |
| (3) | status names the second and that the download failed | true: "machine 0000000000000003 could not be updated: the download of nca-linux-amd64 failed: the source could not be read: connect to 172.31.204.40:8443 timed out"; row `failed`; both events at 7.5 s |
| (3) | deploys succeed with both versions for 5 minutes | true: 313.8 s from `update.stopped` to removing the rule, 62 deploys, 62 succeeded and Ready, slowest call 65 ms |
| (3) | after the rule is removed, `cluster.updates.start()` finishes on all 5 | true: started at 352.1 s, `update.finished` at 365.0 s; all 5 on B, `idle`, no target |
| (4) | reported with a reason that names the file | true: "cannot write /usr/local/bin/.nca.new: Read-only file system (os error 30)" |
| (4) | the update stops | true: m2, m3, m1 moved (2.4, 4.6, 7.9 s), `update.machine_failed` and `update.stopped` at 8.5 s, m5 never changed |
| (4) | the machine keeps running A | true: same inode, SHA-256 and main PID, no daemon stop |
| control | without the guard, m2 is still not active 4 minutes after the start | **true**: 250 s after the `start` call the installed file is still the 17-byte script, the unit `activating (auto-restart)` with 117 restarts, `nca machines` `unreachable`, no `update.machine_failed`, status `updating` with no reason; no guard unit on the machine |

Daemon away, from the journal: 5.58 s on m2 in (1), 121.2 s in (2), 0.14 to 0.24 s per machine that moved in
(3) and (4). In (2), as before, m2's `web` pod was replaced on m5.

Seen besides: the second start after the guard put the old binary back, noted in the first check, did not
appear in (1) this time (one start in the journal). `pod interface guard incomplete; retried every pass`
(`daemon/src/net/ports.rs:439`, a container that was no longer running) was logged 4, 2 and 3 times in (1),
(2) and (4).

### Not covered

As under "Not covered" above; nothing was added.

### Run again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-004
FAST=1 bash docs/testing/1.2.4/daemon/helpers/shared/final/releases.sh build ~/nca127/rel/f-u4/A-noguard A $PWD/$H/noguard.patch
bash $H/final/run.sh releases
bash $H/final/run.sh 1 2 3 4 control
python3 -I $H/analyze.py .run/results/s1      # or evidence/.../assets/VUPD-004/final/s1
python3 -I $H/final/loads.py .run/results/s1
```

## Scenario (1) again, on a GitHub runner

The one rerun to diagnose the failed sentence "zero failed requests". Scenario (1) only; (2) to (4) and the
control were not run.

### What ran

- Product: F (`982a4fc9`); `A` built by the runner, `3d4b1a35…0894bc`, the fixture's bytes. B1 is the
  check's 17-byte script signed as 1.2.6; the signed files in `helpers/VUPD-004/diagnose/b1/` are the same
  bytes as the laptop run's.
- `helpers/VUPD-004/diagnose/` at `6109a014`: `run.sh` sources the committed `../final/run.sh`;
  `EXPECTED.md` (committed before the runs, `665e995f`) names every difference and what is recorded beyond
  the check. `diag.py` was committed before the scenario run. No bound or count changed.
- Runner: 4 CPUs, 16 GB, Ubuntu 26.04 (kernel 7.0.0-1024-azure), one cluster, nothing else running. The
  workflow is `main`'s `record.yml` (`f872adaf`) with the `A.patch` input.
- Scenario run: https://github.com/nabedra/container-apps/actions/runs/51368306862 (2026-12-23, cluster up
  15:26:35, `start` call 15:33:17.9, end 15:37:43 UTC). Ran once.
- Dry run of the harness: https://github.com/nabedra/container-apps/actions/runs/51365382667 (build, one
  cluster up, recorders, down; no client, no update).
- The warm-up was held to the laptop's length: the first request came 338.1 s before the `start` call
  (laptop: 337.9 s).
- Runner's 1-minute load: 1.42 at the `start` call, 0.52 to 3.01 while the clients ran. CPU pressure
  (`some avg10`) up to 31 % in the warm-up and 12 % after `start`.

### Tester's reading

Requests and deploys, split at the `start` call:

| Client | Before: sent, failed | After: sent, failed | Slowest | Laptop, same scenario: before; after |
| --- | --- | --- | --- | --- |
| Route, 20 a second | 6762, 0 | 5061, 0 | 62.7 ms | 6758, 6 failed; 5245, 0 |
| Pod address, 20 a second | 6761, 0 | 5060, 0 | 72.3 ms | 6748, 18 failed; 5244, 0 |
| Deploy, every 5 s | 68, 0 | 51, 0 | 189 ms | 68, 0; 52, 0 |

Times below are seconds after `update.started` (0.75 s after the `start` call).

| Sentence | Observed |
| --- | --- |
| zero failed requests | **true**: 0 of 11,823 route and 0 of 11,821 pod-address requests |
| every deploy succeeds within 10 s | true: 119 of 119 calls, slowest 189 ms; all 119 Ready, the last after at most 16.1 s |
| the first machine to move (m2) is back on A and active within 4 minutes | true: the script at the installed path in the 1.7 s sample, A again in the 5.8 s sample; `update.machine_failed` at 6.5 s; at the end SHA-256 of A, `nca version` 1.2.5, unit active, `active` in `nca machines` |
| the other 4 never changed binary | true: inode, mtime, size and SHA-256 equal before and after; one binary in every 1 s sample to 251 s |
| the status is `stopped`, names the machine and that the new version did not start | true: "machine 0000000000000002 could not be updated: nca 1.2.6 did not start: it exited 3 times, the last time with status 1; nca 1.2.5 was put back"; m2 `failed`, the other four `waiting` |
| `update.machine_failed` and `update.stopped` arrived | true, both at 6.5 s, both naming m2 |

### Recorded beside it

- CPU throttling of the `web` pods (cap 0.05 of a core), periods throttled of all periods at the end of the
  run, from `observe.sh`: m1 9 of 2761, m2 11 of 2773, m3 (the pod-address target) 13 of 5845, m4 10 of
  2713. On the laptop the target had 1057 of 5959 and the others 42 to 98. About 45 s after the clients
  started: target 7 of 514 (laptop 97 of 648).
- No `ListenOverflows`, `ListenDrops`, `TCPReqQFullDrop` or `TCPTimeouts` in any `web` pod's namespace. No
  machine container was throttled at its 2-CPU cap. All `web` pods were the same containers throughout.
- The leader (m1) logged single heartbeat timeouts (`Err(Elapsed(()))`) to followers in the warm-up too,
  281.7, 126.5 and 86.7 s before the `start` call, and three after it (15:35:11, 15:35:36, 15:37:21 UTC),
  besides the expected ones to m2 while it restarted. No election followed and no request failed or was
  slow. So a heartbeat timeout alone does not come with failed requests.
- The proxies' logs hold no warning or error beyond Caddy's two about HTTP/2 and HTTP/3 at each load.
- m2's daemon was away 5.22 s (laptop 5.58 s). `machine.suspected` for m2 at 5.2 s, `active` again a
  second later. The daemon the guard restored started once.

### What this shows and what it does not

- With the same cluster, app, clients, rates, warm-up and release on an idle host, no request failed, before
  or after `start`, and the pods were throttled far less. That fits the reading that the laptop's 18
  pod-address failures came from a pod at 0.05 of a core on a busy host; it does not prove it.
- The cause of the laptop's 6 route timeouts stays unknown: they did not happen here, so nothing new was
  seen about them.
- The runner differs from the laptop in CPU, kernel and load at once; one run on each side does not
  separate them.

### Not covered

Scenarios (2) to (4) and the control. What "Not covered" lists above.

### Assets and running again

`assets/VUPD-004/diagnose/`: `s1/` (every request with its time and result, `probe.jsonl`, `load.log`,
samplers, journals of all five machines without kernel lines, proxy logs, `observe.sh` before the clients,
45 s in and at the end), `analysis.s1.txt`, `loads.txt`, `diag.txt`, `binaries.txt`, `host.txt`,
`check.log.gz`.

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-004/diagnose
gh workflow run record.yml --ref main -f record=VUPD-004 -f ref=final/VUPD-004-diagnose \
  -f patch=docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch \
  -f command="bash $H/run.sh s1 \"\$RECORD_OUT\""
python3 -I $H/diag.py <download>/out/results/s1
```
