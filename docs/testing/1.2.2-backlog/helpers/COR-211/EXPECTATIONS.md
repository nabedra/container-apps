# COR-211 expectations, fixed before any run

## The pass criteria, numbered

1. "In-process cluster, fake runtime, the cluster's real clock (the 10-minute progress deadline is a constant of the daemon and is waited for in real time)."
2. "(a) v2 never ready over healthy v1: `status()` polled every 100 ms for 11 minutes never returns `ready`; `wait_ready` raises `DeploymentFailedError`."
3. "(b) v2 held not ready, then v3 deployed: the waiter on v2 raises `SupersededError` within 2 s of the v3 commit, also when v3 converges in 5 s."
4. "(c) `apps.stop` after a deploy: `stopped`, `DeploymentStoppedError`."
5. "(d) Batch of a healthy app and a failing app: not `ready`; a separate deploy of a healthy app C is unaffected by the failing app."
6. "(e) 20 seeds of random interleavings of deploy, stop and kill: whenever any poll returns `ready`, all pods of that generation were ready at that instant in the fake runtime (zero violations)."
7. "(f) Live, 3 machines: an app of 3 pods ready at v1, deployed at v2 whose pods take 20 s to become ready: `status()` polled every 100 ms is never `ready` while any pod runs v1, and when `wait_ready()` returns every pod of the app runs v2 and no v1 container is listed."
8. "Negative control: a build that derives readiness from the app's current ready pod count fails (a) and (b)."
9. "Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## Readings

| The record says | Read as | Source |
|---|---|---|
| In-process cluster, fake runtime | Live cluster of three Docker machines, all three controllers and voters. The runtime's state is each machine's Docker: its event stream (create, start, die, destroy) and the containers' own logs | decided for this backlog; no reading table covers it |
| `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` | `DeploymentError` with `state` `failed`, `superseded`, `stopped` | reading table |
| `TimeoutError` (specification only) | `DeploymentError` with `state == "timeout"` | reading table |
| `deployment.status()`, `wait_ready` | `Deployment.status()` and `Deployment.wait_ready` of the deploy's receipt (`GET /v3/deployments/{id}`) | SDK |
| kill (in (e)) | `docker kill` of one running pod container of the app, on the machine that runs it | no table covers it |
| a pod is ready in the fake runtime | Its container is running and has answered its readiness probe with 200 since it started. The container writes the line `ready200` to its log before the first such answer; the line's Docker timestamp is the moment | no table covers it |
| at that instant | Some instant between the send of the poll's request and the arrival of its answer. The window is reported | no table covers it |
| the v3 commit | The send of the v3 deploy call, which is at or before the commit, so the measured time is an upper bound. The time from the deploy's answer is reported beside it | no table covers it |
| v3 converges in 5 s | The v3 pod answers its readiness probe with 200 from an age of 2 s; the daemon probes every 2 s. Over a healthy v1 the daemon retires v1's pod only after v3's has been healthy for 10 s (`daemon/src/state/rollout.rs:22`), so the v3 deployment cannot read `ready` within 5 s there. So the sentence is observed twice: over v1 (`b-5s`, the v3 pod ready in about 5 s) and with nothing serving (`b-first`, the v3 deployment itself `ready` in about 5 s). Both times are reported | no table covers it |
| no v1 container is listed | `docker ps -a` on each of the three machines, started as soon as `wait_ready` returned, shows no container of the app's v1 generation; the event stream shows none that existed at the return | no table covers it |

## Fixtures

Every pod: busybox `httpd` on port 8080, health `/cgi-bin/health`, `reserved_cpu=0.02`, `max_cpu=0.5`, `reserved_memory=16Mi`, `max_memory=64Mi`; it exits at once on SIGTERM. `probe=live` always answers 200; `probe=ready` answers 503 until the container is `READY_AFTER` seconds old. A new version is a new `env` value (and, in (f), another image tag). "Never ready" is `READY_AFTER=100000000`. The failing app of (d) runs `sh -c "exit 1"`.

| Part | Apps |
|---|---|
| (a) | `a`, 3 pods; v2 never ready |
| (b) | `b-held` (1 pod; v1, then v2 and v3 never ready), `b-5s` (1 pod; v1, v2 never ready, v3 ready from 2 s) and `b-first` (1 pod; v2 never ready is the first deploy, v3 ready from 2 s) |
| (c) | `c-ready` (2 pods, stopped after `ready`) and `c-rolling` (2 pods never ready, stopped while a waiter waits) |
| (d) | batch of `d-a` (healthy) and `d-b` (exits 1), 2 pods each; then `d-c` (healthy, 2 pods) by its own deploy |
| (e) | `e01` to `e20`, 2 pods each |
| (f) | `f`, 3 pods; v2 ready from 20 s |

## Seeds of (e)

`random.Random(seed)`, seeds 1 to 20, four seeds at a time. Each seed makes a first deploy and then, in a shuffled order, three more deploys, one `apps.stop` and two kills, with one `apps.start` at a random place after the stop (a stopped app stays stopped through later deploys), each after a random pause of 0.3 to 18 s. Each deploy draws `READY_AFTER` from 0, 1, 3 s. The seed draws the controller each operation and each receipt's polls go through. A kill with no running container of the app waits up to 5 s for one, then is recorded as skipped. All receipts of the seed are polled every 100 ms until 3 s after the last receipt reached `ready`, `failed` or `stopped` (at most 60 s after the last operation).

## Bounds and definitions

- A poll is one `Deployment.status()` call; polls of a receipt are started every 100 ms (a slow one delays the next). The number, the longest gap and the longest window are reported.
- (a): polls go on for at least 660 s from the send of the v2 deploy. 0 polls read `ready`. `wait_ready` (timeout 15 min) raises `DeploymentError` with state `failed`.
- (b): for each of the three apps the waiter on v2 was waiting before v3 was sent, raises `DeploymentError` with state `superseded`, and does so at most 2.0 s after the send of the v3 deploy. In `b-5s` and `b-first` v3 reads `ready`, and after that v2 still reads `superseded` and `wait_ready` on it raises the same.
- (c): after the stop, `deployment.status()` and `apps.status(id).state` read `stopped`, and `wait_ready`, called when the app has no pod left, raises `DeploymentError` with state `stopped`; the waiter of `c-rolling` raises the same. No poll after the stop reads `ready`.
- (d): 0 polls of the batch read `ready` (from its send until 30 s after it first read `failed`), and `wait_ready` on it raises. `d-c`: `wait_ready` returns `ready`, no poll reads `failed`, and after its first `ready` every poll reads `ready`.
- (e): 0 violations. A violation is a `ready` poll for which no instant of its window had, in every slot 0 and 1, a container of the receipt's generation that was running and had answered ready. Violations are also classed: a slot whose newest such container had died before the send (the time since the death is reported), or a slot that had never been ready.
- (f): 0 violations of the rule of (e) with 3 slots, and 0 `ready` polls sent while a v1 container was still running. At the return of `wait_ready`: `apps.pods` lists 3 pods, all of the v2 generation and image and ready; no v1 container (above).
- The rule of (e) is also applied to every `ready` poll of the other parts.
- An API call answered `503` that names no leader is sent again for up to 30 s; every such retry is counted and reported. The SDK's own retries are part of a poll's window.
- (b) is the part with a bound in time. It runs first, when the 1-minute load is below 8, after waiting up to 30 minutes. (a), then (c), (d) and (f) side by side, then (e), run during the 11 minutes of (a) on the same cluster.

Beside the criteria, from sentences of the specification: an unchanged redeploy of `a`'s v2 during its rollout follows that generation; a `wait_ready` with a timeout of 30 s on it raises with state `timeout`. They are reported and do not enter the run's exit status.

## Changed after the shake-out, before the counted run

- `b-first` added, and v3 of `b-5s` ready from 2 s instead of 3 s (the shake-out read the `b-5s` v3 pod ready 6.1 s after the send and its deployment 16.7 s after it).
- (e): `apps.start` added and the pause widened from 0.3 to 8 s to 0.3 to 18 s. In the shake-out both kills of the seed found no container because the app stayed stopped, and an update needs more than 10 s to read `ready`, so a kill would hardly ever have followed one.
- The analysis compares the pods' image with v2's digest (`apps.pods` reports the pinned digest, not the tag).

## Negative control

The mutant `readiness-from-count.patch`: the deployment state reads `ready` when the app's ready pod count (of any generation) reaches the wanted count. It runs (a) for 120 s and the three cases of (b) on a fresh cluster. Expected: (a) has `ready` polls and `wait_ready` returns instead of raising; the waiters of `b-held` and `b-5s` return `ready` instead of raising `superseded`. `b-first` has no older pod to count, so this mutant cannot fail it.
