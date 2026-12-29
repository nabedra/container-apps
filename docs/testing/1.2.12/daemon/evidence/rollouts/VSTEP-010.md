# VSTEP-010 · PASS

First attempt, one run of 9.5 minutes, from the release build of 1.2.11 (SHA-256
`ec294cb5c63893152e46e16b4df12dd4263a0c1080b3d10fac1f2f6fb8d02506`) to `nca` 1.2.12 built from
`ffa9b08fafbd8503a9463bea1ec1395dcbc9b2fd` of `release/1.2.12` (SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`), with the
[check](../../helpers/VSTEP-010/check.py) of `0e8044fe2`. The verdict rests on the four readings
[below](#how-it-was-read). The first three were agreed before the run. The fourth was in the check before the run, and
nobody was asked about it.

Three machines, each a container with its own systemd, daemon and Docker, on one laptop. All three are controllers,
m1 and m2 are ingress. The app `web` with a route and 4 pods, the app `side` with 2, and 100 requests a second from
1,000 visitors with a cookie jar, a tenth of them `POST`, half over HTTP/1.1 and half over HTTP/2, in turn over both
ingress machines. The cluster updated itself: `POST /v3/update:start`, with the new program from an HTTPS source of the
check, which held back one machine's copy for as long as (2) took.
[environment.txt](assets/VSTEP-010/environment.txt) has times and load.

| | What | Wanted | Observed |
| --- | --- | --- | --- |
| 1 | Failed requests in the update, 41.7 s, m2 then m3 then m1 | 0 | **0 of 4,173**, the slowest took 0.23 s |
| 1 | Failed from 26 s before the update until the check killed a machine | 0 | **0 of 22,536**, and 0 of 600 over held connections. One `POST` failed after that (reading 4) |
| 2 | At m2, which had moved: deploy with steps, promote, redeploy | conflict with the reason | **409 `conflict`**, three times, and the same text from the CLI |
| 2 | The same at m1 and m3, still on 1.2.11 | an error | **400, 404, 404** at both |
| 2 | What these changed: declaration, history, rollout, containers, events | nothing | **nothing** |
| 2 | Deploy without steps, with one machine moved | as before | **ready, 0 failed**: first answer after 1.04 s (1.53 s on 1.2.11), 10.4% of the requests in its first 2 s (10.5%), last answer of the version before 1.99 s later (2.01 s) |
| 3 | Both declarations deployed again after the update | unchanged, no pod | **`unchanged`, no pod**, twice |
| 4 | First rollout with steps, 20% and 50% of 110 s | every step | **20% for 110.1 s, 50% for 110.6 s, then everybody**; 19.4% and 51.7% of the visitors had it |
| 4 | Pod of the version before whose container is removed at 20% | back with its variables | **after 1.8 s**, with the same image and variables, and only its version in 2,398 answers |
| 4 | Its two pods on a machine that is killed at 50% | the same | **after 65.9 s**, the same apart from the number of the slot, 561 answers |
| 5 | Connections from before the update, asked in the steps | only the version before | **240 of 240**, 60 at each machine in each step, idle for 32 to 198 s |
| 5 | An older ingress program that still takes visitors, in the next rollout | only the version before | **3,160 of 3,160** in 63.3 s, while the new process on m2 gave 19.8% the new version |
| 6 | Backup made at 50%, restored on a machine that was never in the cluster | one version for everybody | **the version before** in all 2,665 answers to 1,000 visitors, 0 of 2,513 failed once its 4 pods were ready |

Raw: [result.json](assets/VSTEP-010/result.json) has every number, with
[update.tsv](assets/VSTEP-010/update.tsv), [votes.tsv](assets/VSTEP-010/votes.tsv),
[rollout.tsv](assets/VSTEP-010/rollout.tsv), [events.json](assets/VSTEP-010/events.json),
[by-second.tsv](assets/VSTEP-010/by-second.tsv), [held.tsv.gz](assets/VSTEP-010/held.tsv.gz) with each request over a
held connection, [failed.tsv.gz](assets/VSTEP-010/failed.tsv.gz) and
[restored-by-second.tsv](assets/VSTEP-010/restored-by-second.tsv).

## Negative control

The same check with a build of `57c6b7ef4`, whose product code is that of `ffa9b08fa`, and
[control.diff](../../helpers/VSTEP-010/control.diff): the daemon sends the steps to every ingress process. It fails (5)
and nothing else. The older program that still takes visitors gave **1,547 of 3,138** answers from the new version,
where the new process on m2 kept to 20.8%. SHA-256
`775032d11f6e050184889ded2d8191f95ba666910cda83cac4c4f8658dacaaa5`, steps of 15 s,
[numbers](assets/VSTEP-010/control/result.json).

The connections from before the update got only the version before in the control too, 240 of 240 (reading 1).

## How it was read

1. **(5) and its control.** By the text of the record alone the control cannot fail. After the update the older process
   finishes its connections, and a finishing process of 1.2.11 stays with the version before while that has pods,
   whatever the daemon tells it. The specification speaks of "an ingress process from before the update". So (5) was
   measured twice, in the run and in the control: as it is after the update, and with the ingress program of 1.2.11 put
   back on m1 after the update, so that an older process still takes visitors. The daemon replaced it after a minute.
2. **(2).** The record says that the three "are conflicts". The [plan](../../../../../../plans/1.2.12/gradual-rollouts.md)
   says: "A deploy with `rollout`, `promote` and `redeploy` are refused with `409 conflict` until the update is over".
   That was judged at the machine that had moved. A machine on 1.2.11 was released without these words. It answered 400
   `resources[0].rollout: unknown field`, 404 `no action "promote"` and 404 `no action "redeploy"`, and there the check
   asked for an error that changes nothing. By the letter these are no conflicts. At m2 the deploy and `redeploy` named
   the update. `promote` said `app "web" has no rollout with steps in progress, so there is nothing to promote`.
3. **"The release build of 1.2.11"** is that build with one change. A cluster installs only what is signed with a key it
   trusts, and the project's key is not on the laptop. The check makes a key for the run and writes its public part, 113
   bytes, over the project's in a copy of the program, then signs the release list with it. 1.2.12 was installed byte for
   byte. [version.txt](assets/VSTEP-010/version.txt) has the hashes.
4. **"No request fails"** was judged from before the update until the check cut the power of m3, 158 s after the update.
   Of the 10,429 requests after that **one failed**: a `POST` that began 0.14 s after the check gave the order, and got a
   502 from m2 after 14 ms. From 0.07 s later on the requests that met m3 waited 1 to 2 s and were answered by another
   pod ([requests around the kill](assets/VSTEP-010/around-the-kill.tsv.gz)). The 502 does not name a pod, so that this
   one was on m3 is concluded from the time. If (1) covers everything that the check did to the cluster, it does not
   hold, by this one request.

## Votes and ready pods in the update

Listed because #968 and #972 had not run in a mixed cluster before. They decide nothing. The API was asked 227 times from
the start of the update until 15 s after it, and always answered.

- `voters_current` and `voters_target` were 3 all the time, and m1, m2 and m3 had the votes.
- `voters_ready` was 3, except in **one answer, 36.3 s after the start: 1, with `quorum_available` false**. That is when
  the leadership went from m1 to m2, before m1 moved. The next answer, 0.3 s later, said 3 again.
- `web` never had fewer than its 4 ready pods, and `side` never fewer than 2.

## Seen besides

- While the older program still took visitors, the next rollout stayed in its first step of 15 s until 74.5 s after the
  deploy. It went on after the daemon had replaced that program.
- The visitors came to the restored machine before it had a pod: 428 requests failed in the first 4.3 s. All 4 pods were
  ready 7.8 s after the restore began. The app's status is `failed` and says that the rollout has to be started again
  with a redeploy.

## Not observed

- The project's own key, its release source and a real network. Machines share one kernel, one disk and one clock here.
- TLS at the ingress. HTTP/2 connections from before the update: the older process ends them, so nobody can ask over
  them again. A held HTTP/1.1 connection gets one more answer, which closes it.
- A machine of 1.2.11 that stays away during the whole update, and more than three machines.

## Before the run

Five tries and two of the control with `ee663e560`, no attempts, none with the final build. The check changed after them:

- The first ended at a certificate of the check. The first control could not fail, which led to reading 1.
- `promote` at m2 was first wanted to name the update. It gives its own reason, which is true, and that is accepted.
- The steps became 110 s long, because the pods of a killed machine need 65 s to come back.
- In one try Docker did not start within 120 s on the machine for the restore. The cause was not found. That machine is
  started before anything is measured since then.
- The votes are listed, and a machine on 1.2.11 has to answer 400 or 404, where any 4xx had been taken.

The last try, right before the run and under the same lock, had short steps and no killed machine. It ran the check as it
is here.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/VSTEP-010/check.py NCA_1.2.11 NCA "$(mktemp -d)/run"
```

`NCA_1.2.11` is the release build, `NCA` the program it moves to. With `--control` and a build with `control.diff` it
runs the control. It needs Docker, 10 minutes and a laptop with a load below 8.
