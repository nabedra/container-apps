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
