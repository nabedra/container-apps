# RES-202 expectations, fixed before any run

## The pass criteria, sentence by sentence

1. "In-process cluster with fake measured resources: 3 machines, each with exactly 1 CPU free that is taken by one pod of a 3-pod app (1 CPU each)."
2. "Deploy v2 of the app. Sampled every 100 ms over 12 minutes of real time:"
3. "the 3 old pods stay ready with unchanged container IDs,"
4. "`pending_pods == 1`,"
5. "no old pod stop event,"
6. "the deployment state stays `pending` (no pod of the new generation is placed) and never `failed`."
7. "Then add a fourth machine: within 60 s the rollout completes with 3 ready v2 pods and ready pods never fewer than 3."
8. "Repeat with a 1-pod app on a full 1-machine cluster plus a joining machine."
9. "Negative control: a build that stops an old pod to free capacity fails the container-ID check."
10. "Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## How the record is read on 1.2

| The record says | Read as | Where it comes from |
|---|---|---|
| In-process cluster | A live cluster of Docker machines, each a systemd container with 2 CPUs, 3 GiB and its own Docker | the reading used in this backlog; no reading table covers it |
| fake measured resources, "exactly 1 CPU free" | Each machine's allocatable CPU is read (`Machine.resources`), and a filler app pinned to it by a label (`requires`) reserves all but 1 CPU. The filler idles. `available.cpu` then reads exactly 1.0, and 0 once the app's pod is on it | no table covers it |
| `1 CPU each` | `reserved_cpu=1`, `max_cpu=1` | table: `cpu` is `reserved_cpu` |
| `AppStatus.pending_pods` | `pending_pods` of the app's entry in `GET /v3/deployments/{id}` (the same `AppStatus`) | table: `/v2` is `/v3` |
| the deployment state | `state` of `GET /v3/deployments/{id}` of the v2 deploy | table |
| container IDs | The ids of the app's containers on each machine's Docker | |
| old pod stop event | A Docker `kill`, `stop`, `die`, `destroy` or `oom` event on an old container, or a cluster event `pod.draining`, `pod.stopped` or `pod.failed` that names an old pod | no table covers it |
| a fourth machine; a joining machine | `nca machine invite --role worker` and `nca join`. The record names no role. No filler on it: it has 1.75 CPU allocatable, so one 1-CPU pod fits at a time | |
| 3 machines | 3 controllers `m1` to `m3`; the fourth is `m4` | |
| 1-machine cluster | A second, separate cluster: `m5` (`nca init`), joined later by `m6` | |

Both variants run at the same time on one Docker network, as two separate clusters, so the 12 minutes are waited once.

The test is `helpers/RES-202/run.sh` with `check.py`, `sampler.py` and `analyze.py`. It makes no random choice, so there is no seed.

## What is sampled, and when

- Every 100 ms, per cluster, from the host, with the SDK: the deployment status (before the v2 deploy returns, `apps.status`), and on a second thread `apps.pods`.
- Every 100 ms, per machine: its Docker's container list (all states, containers with the `nca.alloc` label). Container events are streamed from each Docker, so nothing between two samples is missed.
- Every 10 s: each machine's resources and the leader.
- Baseline: the 3 (or 1) ready v1 pods and their container ids, read before the v2 deploy.
- "The period" is from the return of the v2 deploy call to the start of the `nca join` command, at least 720 s. A sample counts when its request was sent inside it.

## What must hold (per cluster, N = 3 or 1)

- S1: before the v1 deploy each machine reads exactly 1.0 CPU available; with v1 ready it reads 0, and each machine holds one v1 pod.
- S2: the period is at least 720 s.
- P1: in every `apps.pods` sample of the period the N old pod ids are listed, all `ready`, each on the machine it was on.
- P2: in every container sample of the period each machine's running containers of the app are exactly its baseline container, and the machine holds no other container of the app.
- P3: in every status sample of the period `pending_pods == 1`; in every `apps.pods` sample exactly one pod has no machine, and it is of the new generation.
- P4: no Docker stop event on an old container and no `pod.draining`, `pod.stopped` or `pod.failed` naming an old pod, from the send of the v2 deploy to the join.
- P5: every status sample of the period reads `pending`. No sample of the whole run reads `failed`.
- P6: in the period no pod of the new generation has a machine, and no container of the app is created.
- J1: the first status sample that reads `ready`, and the first `apps.pods` sample with N ready pods of the new generation and no old pod, are both answered within 60 s of the start of `nca join`. It is still so in the last sample, at least 20 s later.
- J2: from the return of the v2 deploy to the end of the run, every `apps.pods` sample has at least N ready pods, every status sample has `ready_pods >= N`, and every instant of the container samples has at least N running containers of the app.

The sampling rate reached (median period, longest gap) is reported. It is not a check of the product.

## Negative control

`retire-to-make-room.patch`: the reconciler, and the apply step that checks the release again, let the ready old pod of slot 0 go when its replacement has no machine. It runs on both clusters with a period of 90 s and no join. Expected: P2 fails (the container-ID check), and with it P1 and P4.

## Rules of the run

- A one-off call (init, deploy, invite, list) answered `503` that names no leader is sent again for up to 30 s, and counted. A 100 ms sample is never sent again: its error is written and counted.
- The counted run starts at a 1-minute load below 12, and the join waits for a load below 8, each for up to 30 minutes; sampling goes on while it waits.
- A shake-out with a period of 30 s runs first and is not counted.

## The second run: the join of the 3-pod app alone

Added after the first run, before the second. The first run observed every sentence except the bound of 60 s after the join, which the 3-pod rollout missed (60.56 s) at a high load. The second run (`run.sh OUT_DIR rerun`) repeats that step once, on cluster `a` alone, with the same machines, sizing, join, samples, checks and bounds. No expectation above changes. What differs:

- Cluster `b` is not made (`--only a`). Its two machines are in the fleet and stay idle.
- The hold before the join is 60 s, because the sentences over 12 minutes are already observed. S2 therefore fails by construction, and `run.sh` exits non-zero for it. P1 to P6 are read over these 60 s.
- A 1-minute load below 8 is waited for before the v2 deploy (after the cluster is up) and again before the join, each for up to 60 minutes; then the run goes on. The start waits for a load below 12, as before.
- No shake-out. The negative control is not run again.
