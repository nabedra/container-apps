# Core checks of gradual rollouts, repeated on the final build

Eight checks that were made on an earlier build and that no record of 1.2.12 repeats. They are no record: no verdict
follows from them, and none has a negative control. Run on 2026-12-29 on `nca` 1.2.12 built from
`ffa9b08fafbd8503a9463bea1ec1395dcbc9b2fd` of `release/1.2.12`, SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, with [one check](../../helpers/recheck/core_checks.py).

**Every promise held.** 153 values were judged, each against what the
[plan](../../../../../../plans/1.2.12/gradual-rollouts.md) or [v3.md](../../../../../api/v3.md) promises, written down
before the run. 151 were as wanted. For the other two the expectation was wrong
([below](#where-the-expectation-was-wrong)).

Three machines, each a container with its own systemd, daemon and Docker, on one laptop. All three are controllers, m1
and m2 are ingress. Each app has a route and visitors with a cookie jar, who send 20 to 100 `GET` a second in turn over
both ingress machines, 86,805 in all. The numbers come from two runs: 1, 3, 4, 5, 6 and 8 from the first, 2 and 7 from
the second ([why](#what-broke-in-the-check)). [environment.txt](assets/CORE/environment.txt) has versions, times and load.

| | Wanted | Observed |
| --- | --- | --- |
| **1. The leader dies in every step** (5, 20, 50 of 25 s, 4 pods) | | |
| Daemon killed at 5%, off for 9.0 s. At 20% twice, 4.2 and 5.0 s | another leader goes on where the old one was | each time another one led after **3.6 s** |
| Machine killed at 50%, off for 11.6 s | the step goes on, at most 60 s longer | **28.9 s** instead of 25 |
| Changes of the share | 5, 20, 50, 100, never down | **each once, never down** |
| `next_at` while the leader changed | the same | **moved by 0.0 s**, twice |
| The step comes after `next_at` | -1 to 5 s | **0.57 s** and **0.25 s** |
| Failed of 11,657 requests | 0, apart from those under way at the killed machine | **0**, and [16 at that machine](#the-16-requests-at-the-killed-machine) |
| **2. A backup of seven apps, restored on an empty machine** | | |
| Made at 0%, at 20%, in the last 10 s at 100% | the version before for everybody, the rollout has failed | **version 1** for all 200 visitors of each, deployment `failed`, no `rollout` in the status, `:promote` 409 |
| Made after a failure | the version before | **version 1**, deployment `failed` |
| Made while the version before is kept, after the end, without `rollout` | the new version | **version 2** for all 200 visitors of each, `ready` |
| `:redeploy` of the first four | begins at the first step | **0%, 20%, 50%, 20%** |
| **3. No pods: `:stop`, a scale of 0, the end of `max_runtime`** | | |
| At 20%, three ways | failed, the status says what ended it, starts again with the version before | **so in all three**, as "the app was stopped during the rollout, so the version before serves everybody when it starts again" |
| After a failure, three ways | starts again with the version before | **version 1 only** |
| `:redeploy` after these six | begins at the first step | **20%**, six times |
| While the version before is kept, three ways | starts again with the new version, nothing is kept | **version 2 only**, no `rollout` in the status |
| **4. `rollout` taken out**, at 20% by the clock and at 30% set with `to` | | |
| Everybody gets the new version | yes, after a trial | **11.9 s** and **11.5 s** after the deploy. Version 1 was told to stop after 23 s |
| A new version starts | no | **no**, the pods of version 2 stayed |
| Visitors who went back, failed requests | none | **0**, **0** of 6,658 |
| **5. A container that hangs** (`SIGSTOP`) | | |
| With visitors, at 5% | fails, at most 20 s, no `GET` fails | **4.8 s**, **0** of 3,788 failed. 26 took 3.0 to 5.7 s, sent again to version 1 |
| At 0%, where only its live check notices, once | restarted, the clock of the step starts again, the rollout goes on | restarted after **66 s**, the step ended **20.3 s** after the pod was ready (`wait` is 20 s), `ready` in the end |
| At 0%, three times | the third one fails the rollout | restarted after 68, 66 and 66 s, **failed at the third** |
| **6. A container that exits** | | |
| 3.0 s after it was ready, in the first step | fails at once | **0.89 s** after the exit |
| Three times later in a step | the first two only start the clock again, the third fails | the next step was due **30.0 s** after the pod was ready, twice (`wait` is 30 s). **Failed 0.59 s** after the third |
| 3.7 s after everybody had it | fails | **0.58 s** after the exit. All 4 old containers still ran |
| While the version before is kept | nothing changes | **`kept` at 100%**, only version 2 answered |
| Failed of 7,104 `GET` | 0 | **0** |
| **7. A deploy key and a read key with `nca`** | | |
| 15 commands with a key that must not: `promote`, `promote --to`, `rollback`, `redeploy`, `redeploy --image` | exit 1, `forbidden`, nothing changes | **15 of 15**. Declaration, history, share, containers and events stayed |
| The same five with the deploy key on its own app | they work | **exit 0**, each with its effect |
| An admin afterwards on the other app | works, so it was the key that was refused | **exit 0** |

`result.json` has each value with what was wanted and the words that promise it, for the
[first](assets/CORE/first/result.json) and the [second](assets/CORE/second/result.json) run. Beside them are each app's
status over time and, for some, what its visitors got each second. Seconds count from the start of the app's first
version.

## Number 8: two cases of FT-202

An app **without** `rollout`, 3 pods, whose new version crash-loops, and one whose new version never gets ready. No record
of 1.2.12 and no test of the repository suites has these. [VNET-003](../../../../1.2.0/daemon/STATUS.md) asks for the second
one too. They are two cases of
[FT-202](../../../../daemon/rubrics/fault_tolerance.csv) and **no new verdict of it**: its last finished run, on 1.2.5, is a
[PARTIAL_PASS](../../../../1.2.5/daemon/evidence/recheck/FT-202.md).

| | Wanted | Exits at once with code 3 | Never passes its ready check |
| --- | --- | --- | --- |
| The deploy | `failed`, 12 to 30 s and 595 to 620 s | **`failed` after 12.2 s** | **`failed` after 600.7 s** |
| The reason | names it | "is crash-looping: container exited with code 3 (5 exits)" | "did not become healthy within 10 minutes: container running: waiting for the readiness check" |
| The 3 old containers, 20 s later | the same, still running | **the same, 0 restarts** | **the same, 0 restarts** |
| Answers until the next deploy | only the version before | **2,107**, all from version 1 | **12,613**, all from version 1 |
| Failed requests, up to the end of the next deploy | 0 | **0** of 2,916 | **0** of 12,921 |
| A version that works, deployed next | takes over | **`ready`**, only its 3 pods ran | **`ready`**, only its 3 pods ran |

All three new pods started at once, as [v3.md](../../../../../api/v3.md) says and as on 1.2.5, where FT-202 asks for at most
one. After the failure one stayed. The three that never got ready were started again once, after almost 6 minutes: the start
has 5 minutes, and then the live check counts.

**What FT-202 also asks for and was not run:**

- An image whose pull fails.
- A pod that gets ready after 9:30 minutes, which has to pass, and one after 10:30, which has to fail.
- Both negative controls: a build that rolls back after a failure, and one that removes an old pod when its replacement
  starts.
- The old pods asked every second for 12 minutes. Here the containers were compared before and after, and Docker reported
  no end of any.
- Requests for 5 minutes against the crash loop. Here it was under a minute, at 50 a second.
- That the history gains only the new revision, and that `wait_ready()` raises. Neither was looked at.
- The run in one process with a fake Docker.

## The 16 requests at the killed machine

All went to m2, the machine that was killed at 50%. The times are seconds from the moment it was gone. Every other request
of the 11,657 was answered.

| Begun | Ended |
| --- | --- |
| -0.218, -0.199 | at once, connection refused |
| -0.169, -0.159, -0.139, -0.089, -0.079, -0.068, -0.058, -0.049, -0.038, -0.029, -0.020, -0.009, 0.001, 0.010 | after 10 s, the client's limit |

The visitors left m2 right after that, as behind a load balancer. [clock-failed.tsv](assets/CORE/first/clock-failed.tsv) has
the 16 lines. 16 visitors got version 1 once more: 13 within 0.7 s of the kill, 3 when the machine was back. Their pod of
version 2 was gone, and a `GET` that breaks at the new version is sent once more to the version before.

## Where the expectation was wrong

Two values of number 3 are marked `"ok": false`. After `:stop` and after the end of `max_runtime` while the version before
is kept, and a new start, the deployment reads `stopped`, "app activation stopped". The check wanted `ready`. Neither text
promises a state there, and the deployment of an app that was stopped has read `stopped` since 1.2.0. The app itself was
`ready` with version 2. The check now only notes that state.

## Seen besides

**No pods in the last 10 s at 100%,** when everybody has the new version and it is judged once more. The plan says that the
new version has not passed yet. When this ran, v3.md said "once everybody has the new version" and named no 10 seconds. So
this was written down and not judged. The program does what the plan says, for `:stop`, a scale of 0 and `max_runtime`
alike: the rollout has failed and the app starts again with version 1. Visitors got `503` while there was no pod and for 8
to 14 requests after the start, then only version 1. All 296 visitors who had had version 2 got version 1.

After the restore the visitors asked before there was a pod: they got `503` for the first 6.0 to 7.8 s, and no request
failed after that.

## What broke in the check

In the first run `keys` ended with an error in its last lines, after 11 values that were as wanted. The harness ends a
visitor process with the thread that started it, and `keys` and `backup` started theirs from threads that ended at once. So
there were no visitors. The run was stopped when `backup` had begun and number 8 was complete. Both parts then start their
visitors from a thread that stays, and ran again from their beginning on a new cluster. All numbers for 2 and 7 are from
there. The 11 values of `keys` in the first `result.json`, and the error after them, are not counted above.

The check in the repository differs from the one that ran in three things: the state of the deployment above is a note, it
finds the harness from its own place, and its cluster is called `nca-core`. Some comments and names of promises are worded
anew too. As it is now it has not run.

## Not observed

- `POST`, HTTP/2 and TLS at the ingress, and visitors without cookies.
- Real machines and a real network. The machines share one kernel, one disk and one clock.
- 1: the leader killed at 100%, and a cluster without a majority ([VSTEP-008](../rollouts/VSTEP-008.md) has that).
- 2: a restore onto more than one machine, and a backup made while the leader changes.
- 5: a hang with visitors that only the live check ends, one at 100%, and an app with a single pod.
- 6: exits of several new pods, and of the version before at the same time.
- 7: keys of the other scopes, and the calls without the command line ([VSTEP-009](../rollouts/VSTEP-009.md) has these).
- 8: an app without a route.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/recheck/core_checks.py NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker, 16 minutes and a laptop with a load below 8. `--only keys backup` runs these parts.
