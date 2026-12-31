# VUPD-007

On 2026-12-31 every sentence and the control were observed in the first judged run.
An update from 1.2.12 to 1.3.1 that did not go straight through left the cluster
whole: a worker was off, a controller on 1.2.12 led again halfway, and versions that
never answer were deployed on the way.

[Output](assets/VUPD-007/run.txt) ·
[Journals, shortened](assets/VUPD-007/journals.txt.gz) ·
[Deploys](assets/VUPD-007/deploys-deploy.tsv.gz) ·
[Commands and fixture](../../helpers/VUPD-007/README.md)

## What ran

The published 1.2.12 (SHA-256 `fec46243…`) and 1.3.1 as for a release, both with only
the 113-byte release key replaced by the run's own. The daemon is that of PR #1119
(tree `8f1494e13d38`), the helpers are `281309720`. It ran on a GitHub runner with 4
CPUs, Linux 7.0.0-1024-azure and Docker 29.4.2, in 989 s, and cost nothing. The
machines were five Docker containers with systemd.

## What was seen

| Sentence | Observed |
| --- | --- |
| (1) Same state | All 115 tables the same on the three controllers, at entry 2468 after the move and at 2472 at the end. 175 of 175 deploys of the 1.2.12 SDK accepted (slowest 1.6 s) and ready (slowest 15.1 s) |
| (2) An old controller leads again | On the second stop of a leader, 8.4 s after a deploy that was on trial. That deploy was ready after 11.8 s, a new one sent to the old leader after 0.5 s. None of the 29 containers of other apps stopped or restarted |
| (3) A full worker | It held 3.75 of 3.75 CPU before the move. Afterwards the same pods count for 4.59, and for 60 s none of the 22 containers stopped, moved or restarted. The app deployed next waited with `no machine has room: needs 0.05 CPU, 64Mi memory`, its old pod went on answering, and it was ready 13.1 s after the large app had stopped |
| (4) What is refused | See below |
| (5) A version that never answers | It never took over, in the mix neither. See below |
| (6) A worker that is off | The other four ran 1.3.1, the status stayed `updating` and a deploy became ready. It moved 9 s after its return, and the update was over |
| Control | The changed row (`quota`) and the container restarted by hand were both reported |

| Asked while the versions differ | An updated controller | The controller on 1.2.12 |
| --- | --- | --- |
| A sandbox | 409 `sandboxes require every controller and worker to finish updating to nca 1.3.0 or later` | 404 `no such route` |
| `max_cpu` or `max_memory` without a maximum | 409 `needs nca 1.3.1 on every machine: try again once the update of the cluster is over` | 400 `None (no maximum) needs nca 1.3.1 on every machine of the cluster` |
| A limit on what pods reserve | 409 `needs nca 1.3.1 on every machine: try again once the update of the cluster is over` | 400 `reserved_cpu_milli: unknown field` |

A version that takes every request and never answers, for an app with 3 pods and 10
requests a second at each of two ingress machines:

| When | Its deploy | Answered 200 of sent in that part | Slowest |
| --- | --- | ---: | ---: |
| Old leader, one new and one old ingress | Failed after 10.7 s | 910 of 910 | 3.0 s |
| New leader, one old and one new ingress | Failed after 11.0 s | 913 of 913 | 3.0 s |
| Every machine on 1.3.1 | Failed after 10.6 s | 1,482 of 1,482 | 3.0 s |

It was watched for 40 s in the mix and for 60 s after it. A request that reached the
bad pod waited 3 s and was then answered by another pod. We had expected that the
version could still take over while versions differ, as on 1.2.12. That was not
seen, here or in the one trial before that tested it. The three trials before those
did not: their test server failed its own health check, so no new version got ready.

## Apart from the verdict: a machine that is lost for good

These runs judge nothing. In each, an app got 20 requests a second and another a
deploy every 5 s, and the machine was switched off and never came back, unless the
table says so. They ran on GitHub runners, with [lost.py](../../helpers/VUPD-007/lost.py).

| What is lost | Alone | Way out | Requests answered, deploys ready, of sent |
| --- | --- | --- | --- |
| [A controller, before the update](assets/VUPD-007/lost-before-controller.txt) | Stuck. `nca update` starts an update all the same, and nothing moved for 11 minutes. Removing the machine and joining a new one worked in 3 s, but the new one got no vote and nothing moved | 1.3.1 by hand on the two others: over 15 s after the second, then 3 of 3 voters | 17,668 of 17,668, 177 of 177 |
| [The same, and no client starts the update](assets/VUPD-007/lost-before-daily.txt) | Stuck. The cluster's own daily check started the update, 13 minutes after the loss. Then the same | The same: over 14 s after the second, then 3 of 3 voters | 24,011 of 24,011, 241 of 241 |
| [The same, and it comes back with its data](assets/VUPD-007/lost-before-returns.txt) | Stuck for 3 minutes | It comes back: over 40 s later | 4,777 of 4,777, 48 of 48 |
| [A controller, while the first one downloads](assets/VUPD-007/lost-during-none-moved.txt) | That one moves, then stuck. A new controller even got 1.3.1, but no vote | 1.3.1 by hand on the last one: over after 16 s, 3 of 3 voters | 7,983 of 7,983, 80 of 80 |
| [The only controller that has moved](assets/VUPD-007/lost-during-one-moved.txt) | The next one, already on its way, moves. Then stuck | The same: over after 14 s, 3 of 3 voters | 7,993 of 7,993, 80 of 80 |
| [One of two that have moved](assets/VUPD-007/lost-during-two-moved.txt) | Goes on to the end, as the third was already on its way. Then a new controller joined and voted within 4 s | None needed | 1,642 of 1,642, 16 of 17; the other was replaced by the next deploy of its app |
| [One worker before, one during the update](assets/VUPD-007/lost-workers.txt) | The three controllers move, then it waits for the workers | `nca machine remove ID --force` for both: over 1 s later | 2,153 of 2,153, 22 of 22 |
| [A controller, replaced before the update](assets/VUPD-007/lost-before-prevented.txt), with automatic updates off | The new one voted 2 s after it had joined. `nca update` then took 35 s to the end | None needed | 1,147 of 1,147, 12 of 12 |

The slowest request took 1.0 s, and the slowest deploy 1.5 s to be accepted. After
each case all 115 tables were the same on the three controllers that were left or
had joined.

**Why.** While an update is open, no controller gets or loses its vote
(`daemon/src/cluster/voters.rs`), and no controller moves while that would leave no
majority (`daemon/src/update/cluster.rs`). With one of three lost, each waits for the
other. Both files are the same in 1.2.12 and 1.3.1. The status says `updating`
without a reason, there is no time limit and no command ends an open update.

**Ways out**, both shown:

1. The lost controller comes back with its old data. The rest goes on by itself.
2. The new program by hand on each controller that still runs 1.2.12, one after the
   other and the leader last:

       install -m 755 nca-linux-amd64 /usr/local/bin/nca
       systemctl restart nca

   The lost controller is replaced before or after that with
   `nca machine remove ID --force` and `nca join`. It gets its vote once the update
   is over.

**Prevention.** With `automatic: false` in the `updates` resource before a controller
is replaced, no update starts at the daily check. A resource without `source` puts
an own source back to the default.

## Apart from the verdict: a controller that was put back to 1.2.12

When 1.3.1 starts on the first controller but does not become an active member
within 2 minutes, 1.2.12 is put back and the update stops. The status names the
machine: `machine 0000000000000002 could not be updated: nca 1.3.1 started but was
not an active member of the cluster within 2 minutes; nca 1.2.12 was put back`.
`nca update` and `nca update status` print it, `nca status` does not (read in the code).

Its state then has six tables that 1.2.12 does not know: `disk_slot`, `pod_least`,
`quota_reserved`, `sandbox`, `sandbox_holding` and `sandbox_snapshot`. It works as
before. But if it is away so long that it needs a snapshot from a leader on 1.2.12,
it refuses that with `snapshot lacks table disk_slot` and its daemon stops again and
again. It did not recover by itself in 140 s. The other two controllers and
deploys went on. The fault is in the published 1.2.12.

| Repair | Update stopped | Update open |
| --- | --- | --- |
| The program of 1.3.1 by hand on that controller | [It answered at once. `nca update` then took 32 s to the end](assets/VUPD-007/rare-program-by-hand.txt) | It voted again after 16 s and the update ended by itself |
| `nca machine remove ID --force` and `nca join` | [3 of 3 voters after 6 s. `nca update` then took 38 s to the end](assets/VUPD-007/rare-remove-and-join.txt) | [Stuck as above, until 1.3.1 was put on the other controllers by hand](assets/VUPD-007/rare-update-open.txt) |

After each, all 115 tables were the same on the three controllers.

How long such an absence is can only be estimated. A leader takes a snapshot every
10,000 entries of its log and keeps the last 1,000, so it is between 1,000 and
11,000 entries. [Measured on this small cluster](assets/VUPD-007/log-entries.txt):

| What the cluster does | Entries a minute | Absence, about |
| --- | ---: | --- |
| 7 pods, no deploys | 7 | 2.4 to 26 hours |
| Also a usage webhook with its default window | 9 | 1.9 to 20 hours |
| The same with a window of 10 s | 24 | 42 minutes to 8 hours |
| Also a deploy every 5 s | 153 | 7 to 72 minutes |

## Trials

Trials judge nothing and are listed in [ATTEMPTS.md](../../../ATTEMPTS.md).
