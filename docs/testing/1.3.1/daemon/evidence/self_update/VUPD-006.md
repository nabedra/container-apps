# VUPD-006

On 2026-12-31 every sentence and the control were observed in the first judged run.
A cluster on the published 1.2.12 found 1.3.1 at its own daily check and moved all
five machines to it. No request, deploy or data was lost, no pod restarted, and what
is new in 1.3.1 worked on that cluster afterwards.

[Output of the check](assets/VUPD-006/check.txt) ·
[Output of the control](assets/VUPD-006/control.txt) ·
[Programs](assets/VUPD-006/build.txt) ·
[Journals, shortened](assets/VUPD-006/journals.txt.gz) ·
[Commands and fixture](../../helpers/VUPD-006/README.md)

## What ran

| Version | Program | Checks for updates |
| --- | --- | --- |
| 1.2.12 | The published `nca-linux-amd64`, tag `v1.2.12` at `821c59b81575a77556e80e4e124327ac13020bb3`, SHA-256 `fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928`, its signature checked | Once a day, unchanged |
| 1.3.1 | Built as for a release from the daemon of PR #1119 (tree `8f1494e13d38`), signed with the list of `scripts/release/updates_from.json`: `1.2.12`, `1.3.0` | Once a day |

In both only the 113-byte release key was replaced by the run's own. The helpers are
`65fec0600`. One EC2 m7i.2xlarge (8 CPUs, Ubuntu 24.04, Linux 7.0.0-1021-aws, Docker
29.1.3) ran three controllers and two workers as Docker containers with systemd.
It ran for 40 minutes and cost $0.27, and nothing was left.

1.2.12 checks once a day at a time that follows from the cluster's random ID. So the
helper set up and purged small clusters until one had its check 8 to 17 minutes
ahead. That was the sixth of machine 2, and the other machines joined it.

The program that started the run and waits for its end was lost at about 12:41 UTC,
when the tester's computer was restarted. The check runs on the EC2 machine and does
not need it: it had ended by then and the control went on. The results were
fetched by the same runner afterwards.

## The move

1.3.1 was offered 541 s before the daily check. The cluster found it 0.8 s after the
time that its status had named, and no client started the update.

| | |
| --- | ---: |
| From the check to all five machines on 1.3.1 | 177.4 s, of which 150.0 s were the two held downloads |
| Order, with the starting leader in bold | 1, 3, **2**, 4, 5; machine 1 took the lead before 2 moved |
| Status polls with two machines updating, or without an answer | [0 of 870](assets/VUPD-006/1.3.1-status.txt.gz) |
| Route through ingress 1: HTTP 200 of sent (during the move), slowest | [5,073 of 5,073 (3,566)](assets/VUPD-006/1.3.1-route-m1.tsv.gz), 18.4 ms |
| Route through ingress 2 | [5,070 of 5,070 (3,565)](assets/VUPD-006/1.3.1-route-m2.tsv.gz), 8.7 ms |
| Pod on another machine | [5,068 of 5,068 (3,565)](assets/VUPD-006/1.3.1-pod.tsv.gz), 10.8 ms |
| Deploys with the SDK of 1.2.12: accepted and ready of sent (during the move) | [51 of 51 (36)](assets/VUPD-006/1.3.1-deploy.tsv.gz) |
| Slowest acceptance / ready | 25 ms / 12.1 s |

All five daemons ran the offered file, and the last deploy of each app was on all
three controllers.

## What was there before

- All 14 pods kept ID, creation time and machine. The 13 containers kept ID, start
  time and no restart. One pod had no container, because it waited for its limit.
- The three files on each of 6 disks had the same SHA-256.
- Apps with their labels and routes (7), limits (3), secrets (2), tokens (6) and
  volumes (7) read the same with the SDK of 1.2.12. The token for one app read it and
  got a 403 for another. Deploying the app of the route again changed nothing.
- The comparison of the tokens leaves out invitations that have expired. Machines join
  with one, and it lasts 15 minutes.
- The sleeping app started no pod during the move. Its first request afterwards was
  answered 200 after 0.1 s by a new pod with the secret set on 1.2.12.
- The limit of 2 CPUs held back the same third pod with the same words, `holds 2 of
  its quota of 2 cores and this pod needs 1`, and it started once the limit was 3 in
  the old form. The environment over its limit lost no pod.

## While versions differed

The third controller and then the last worker got their download at a rate that took
75 s. Meanwhile:

| Asked | An updated controller, both times | The controller on 1.2.12 |
| --- | --- | --- |
| A limit on what pods reserve | 409 `needs nca 1.3.1 on every machine: try again once the update of the cluster is over` | 400 `reserved_cpu_milli: unknown field` |
| `None` as both maximums | 409, the same words | 400 `None (no maximum) needs nca 1.3.1 on every machine of the cluster` |
| Both in the old form | Accepted | Accepted |

No controller had anything of the refused ones, then or after the move. A new version
of the app with a disk on the last worker was ready after 1.5 s with its files. The
two daemons that were held stayed the same process, did not panic and logged no line
of level ERROR.

## After the move, on the same cluster

- **A bad version without a disk** failed after 2 s, when it had answered 500 to 3 of
  3 requests. All 1,979 GETs were answered 200 and the 3 old containers went on. One
  pod of the bad version stayed, without requests.
- **A bad version with a disk** exited three times, and the app went back by itself.
  It answered 1.4 s after the first exit with the same files, and the status says that
  the update failed. All 199 requests were answered, the slowest after 2.6 s.
- **A limit of 0.3 CPU on what pods reserve** let three of four pods start. The
  fourth waited with `reserves 0.3 of its quota of 0.3 cores and this pod needs 0.1`.
- **An app with `None` as both maximums** was ready, the app and its pod read as
  having none, and Docker had no limit for it. `null` in the API was accepted and
  means what the pod reserves: 0.1 CPU and 64 MiB.

## Usage

| | |
| --- | ---: |
| Batches | 99, numbers 1 to 99, each with a good signature |
| Sent twice | 0 |
| Records | 2,528 of 45 series, each starts where the one before ended |
| Pod time against the event log | 82 pod intervals of 19 apps, at most 1 ms off for an app |
| Reserved CPU | At most 25 core-ms off for an app |
| Disk time | At most 5 ms off for a volume slot |
| CPU used by `web` | 29,382 of the 29,824 ms that its 4 containers counted. 1.5% is missing |

## Negative control

On a cluster of its own, whose daily check came at 12:43:33 UTC:

- **(a)** The same 1.3.1, signed for updates from 1.3.0 only, was refused: `release
  1.3.1 can't take over from nca 1.2.12: its updates_from lists 1.3.0`. The check
  reported that (1) does not hold.
- **(b)** A 1.3.1 that removes the containers it finds at its start, waits 3 s and
  counts 30 s of every open meter again was started by hand. The check reported all
  three: [65 of 2,069 requests to the pod](assets/VUPD-006/control-pod.tsv.gz) not
  answered within 2 s, 14 of 14 containers others than before, and 11 to 120 s too much
  pod time for 12 of 13 apps. The two routes lost no request there, because another pod
  answered.

## Rehearsals

Tries that judge nothing are listed in [ATTEMPTS.md](../../../ATTEMPTS.md). The last
full one, on a GitHub runner, moved in 176.9 s and answered all 15,183 requests.
