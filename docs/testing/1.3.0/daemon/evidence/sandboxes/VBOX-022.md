# VBOX-022

On 2026-12-30 every sentence and the control were observed in one run on the
shipping version `18ad54a4c`. The published 1.2.12 program updated itself to 1.3.0
and then to a higher release. No request and no deploy failed, a running sandbox
kept its VM, and sleeping ones woke with the same programs on the new engine. An
earlier run on `1c67938a9` gave the same result.

[Output and hashes](assets/VBOX-022/shipping-run.txt) ·
[Journals](assets/VBOX-022/shipping-journal.txt) ·
[Machine](assets/VBOX-022/shipping-machine.txt) ·
[Commands and fixture](../../helpers/VBOX-022/README.md)

## What ran

| Version | Program | Checks for updates |
| --- | --- | --- |
| 1.2.12 | The published `nca-linux-amd64`, tag `v1.2.12` at `821c59b81575a77556e80e4e124327ac13020bb3`, SHA-256 `fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928`. Only its 113-byte release key was replaced by the run's own | Once a day, unchanged |
| 1.3.0 | Built from `18ad54a4c` with the run's key. Its engine is the rebuilt one, SHA-256 `03463470c2a406b85bea2c9ff19a91dda3a6b6a8dda6b29276541acfc7015037` | Every 60 seconds |
| 1.3.1 | The same source with a higher version. Its engine file has one more byte, so it is a new file that reads the same saved memory | Every 60 seconds |

The helpers are `cd3d44755`. One EC2 m8i.2xlarge with nested KVM (Ubuntu 26.04,
Linux 7.0.0-1021-aws, Docker 29.1.3) built the programs and ran five machines as
Docker containers with systemd 257: three controllers and two workers. In worker 4
the group of `/dev/kvm` had no name and `/dev/net/tun` had mode 0600. It cost
$0.16 and nothing was left.

The machines were not factory-fresh. 1.2.12 checks once a day at a time that
follows from the cluster's random ID. So the helper set up and purged small
clusters on machines 1 to 3 until one had its check a few minutes ahead. That
was the 25th cluster of machine 2, and the other machines joined it.

## Both updates

No client started an update. The signed 1.3.0 was published 487 s before 1.2.12
found it at its daily check. 1.3.1 was found 2.6 s after its publication.

| | To 1.3.0 | To 1.3.1 |
| --- | ---: | ---: |
| Discovery to all five machines | 41.6 s | 38.7 s |
| Order, with the starting leader in bold | 1, 3, **2**, 4, 5 | 2, 3, **1**, 4, 5 |
| Route: HTTP 200 of sent (during the move), slowest | [1,742 of 1,742 (832)](assets/VBOX-022/shipping-1.3.0-route.tsv.gz), 7.6 ms | [849 of 849 (773)](assets/VBOX-022/shipping-1.3.1-route.tsv.gz), 6.8 ms |
| Pod: HTTP 200 of sent (during the move), slowest | [1,739 of 1,739 (832)](assets/VBOX-022/shipping-1.3.0-pod.tsv.gz), 7.0 ms | [847 of 847 (773)](assets/VBOX-022/shipping-1.3.1-pod.tsv.gz), 6.7 ms |
| Deploys accepted and ready of sent (during the move) | [18 of 18 (9)](assets/VBOX-022/shipping-1.3.0-deploy.tsv.gz) | [9 of 9 (8)](assets/VBOX-022/shipping-1.3.1-deploy.tsv.gz) |
| Slowest acceptance / ready | 25 ms / 12.1 s | 23 ms / 12.6 s |
| Status polls with two machines updating | [0 of 424](assets/VBOX-022/shipping-1.3.0-status.txt.gz) | [0 of 202](assets/VBOX-022/shipping-1.3.1-status.txt.gz) |

- In the journals too, each machine runs the new version before the next one
  starts its download. All five running programs had the published hash.
- The 1.2.12 SDK deployed every 5 s, to five apps in turn. The rubric asks for
  "every deploy accepted within 10 s with ready pods". The 10 s are read as the
  bound of the acceptance, as in the runs before. A replaced version is ready only
  after its 10-second trial, so those deploys took 11.5 to 12.6 s to be ready. The
  first deploy of each app took 0.5 s.
- After each update the last write to each of the five apps was on all three
  controllers.
- The four `web` pods kept their IDs, creation times, container IDs, start times,
  zero restarts and four different disk hashes. The label, the route, the quota
  (2 CPUs, 1 GiB, 4 pods) and the token limited to `app/web` stayed as they were.

## Sandbox operations before the update had finished

A create and a request for a sandbox key were sent while controllers moved and
again while workers moved. All six were refused.

| Asked | Create | Sandbox key |
| --- | --- | --- |
| An updated controller, both times | 409 | 409 |
| A controller still on 1.2.12 | 404 `no such route` | 400 `unknown variant sandbox` |

The 409 says `sandboxes require every controller and worker to finish updating to
nca 1.3.0 or later`. The older writes sent beside them were on all three
controllers afterwards, and no sandbox or key existed.

## The two sandboxes

Both started on 1.3.0, in 0.55 and 0.49 s. One kept running and one slept. Each
had a value on its disk, and a program that held another value only in memory.

| Moment | Disk | Boot and program | Engine | `restarted_at` |
| --- | --- | --- | --- | --- |
| Running one, after worker 4's daemon restarted | Same | Same | Same process and start time, 1.3.0 | None |
| Sleeping one, first wake on 1.3.1 | Same | Same | New process, the file of 1.3.1 | None |
| Running one, put to sleep and woken on 1.3.1 | Same | Same | New process, the file of 1.3.1 | None |
| Control: saved with another CPU model | Same | New boot, no memory value | New process | New |
| Control: saved state the engine cannot read | Same | New boot, no memory value | New process | New |

The controls are simulated. The helper changed the CPU model or the state file
that lies beside the saved memory. No machine with another CPU was used. In the
last case the journal shows the engine start, stop and start again: it refused
the saved state itself, and the sandbox then started from its disk.

## Earlier runs

**2026-12-30, `1c67938a9`, helpers `52bb730f2`.** Every sentence and the control
were observed, from the same published program. The moves took 41.5 and 38.6 s,
and all 5,120 requests and 27 deploys succeeded. After it the daemon got a new way
to start engines and to handle one that ended, and the engine was rebuilt.
[Output and hashes](assets/VBOX-022/published-run.txt) ·
[Journals](assets/VBOX-022/published-journal.txt) ·
[Machine](assets/VBOX-022/published-machine.txt) ·
[Samples](assets/VBOX-022/)

**2026-12-29, `b27530db2`, WSL Ubuntu.** It started from a local build of the
1.2.12 tag, because the release was not published yet. All 7,424 requests and 38
deploys succeeded and the moves took 46 and 47 s. Worker 4 then said it was ready,
but its first sandbox failed with HTTP 409 `sandbox did not start`: systemd stopped
its engine at the GROUP step, with exit status 216. So the wakes and the control
were not observed.
[Run and hashes](assets/VBOX-022/run.txt) ·
[Worker observations](assets/VBOX-022/worker.txt)
