# COR-211 on the commit that ships: what is expected, fixed before the first run

Record: `docs/testing/daemon/rubrics/correctness.csv`, COR-211 "Deployment status belongs to its own
generation". Product under test: `release/1.2.5` at `982a4fc9` (F). Both builds are release builds made
on the GitHub runner (`cargo build --release --locked`) by the `record` workflow. Nothing here is changed
after a run.

The check is the one of the 1.2.2 backlog run (`docs/testing/1.2.2-backlog/helpers/COR-211/`, on `main`;
evidence `docs/testing/1.2.2-backlog/evidence/COR-211.md`), brought to the 1.2.5 fixture and a runner. Its
parts, apps, seeds, counts, bounds and analysis are kept.

## The pass criteria, numbered

1. "In-process cluster, fake runtime, the cluster's real clock (the 10-minute progress deadline is a
   constant of the daemon and is waited for in real time)."
2. "(a) v2 never ready over healthy v1: `status()` polled every 100 ms for 11 minutes never returns
   `ready`; `wait_ready` raises `DeploymentFailedError`."
3. "(b) v2 held not ready, then v3 deployed: the waiter on v2 raises `SupersededError` within 2 s of the v3
   commit, also when v3 converges in 5 s."
4. "(c) `apps.stop` after a deploy: `stopped`, `DeploymentStoppedError`."
5. "(d) Batch of a healthy app and a failing app: not `ready`; a separate deploy of a healthy app C is
   unaffected by the failing app."
6. "(e) 20 seeds of random interleavings of deploy, stop and kill: whenever any poll returns `ready`, all
   pods of that generation were ready at that instant in the fake runtime (zero violations)."
7. "(f) Live, 3 machines: an app of 3 pods ready at v1, deployed at v2 whose pods take 20 s to become
   ready: `status()` polled every 100 ms is never `ready` while any pod runs v1, and when `wait_ready()`
   returns every pod of the app runs v2 and no v1 container is listed."
8. "Negative control: a build that derives readiness from the app's current ready pod count fails (a) and
   (b)."
9. "Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence
   folder."

## Where two texts cannot both hold, and the reading checked

1. **In-process cluster and fake runtime.** The record words (a) to (e) so. F is a release whose change for
   this record is that "a container that dies is seen at once": the daemon follows the runtime's events
   (`daemon/src/machine/events.rs`, `daemon/src/docker.rs` `follow`). The repository's fake runtime has no
   events (`daemon/src/lib.rs:137`, the default `follow` waits for ever; `daemon/tests/support/fakes.rs`
   does not replace it), so an in-process run would not observe the product that ships. **Read as: the
   whole record on a live cluster of three machines**, as the earlier check did. The runtime's state is each
   machine's Docker: its event stream and the pods' own logs. The in-process wording is reported as not
   observed.
2. **"also when v3 converges in 5 s".** Over a healthy v1 the old pod is kept until the new one has been
   healthy for 10 s (COR-210: "only then is the old pod it replaces drained"), so a v3 deployment cannot
   read `ready` within 5 s there. **Observed twice**: over v1 (`b-5s`, the v3 pod itself ready in about
   5 s) and with nothing serving (`b-first`, the v3 deployment itself `ready` in about 5 s). Both times are
   reported; the 2 s bound is checked in both and in `b-held`.
3. **"at that instant".** A death cannot be in the cluster's state before the daemon has heard of it and
   committed it. The record allows no time for that and names none. **Read literally, with no allowance**:
   a `ready` poll is a violation when no instant between its send and its answer had all slots ready. The
   times from a death to the last stale poll are reported beside it, so that another reading can be judged.

## Other readings (from the earlier check and the 1.2 reading table)

| The record says | Read as |
|---|---|
| `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` | `DeploymentError` with `state` `failed`, `superseded`, `stopped` |
| `TimeoutError` (specification only) | `DeploymentError` with `state == "timeout"` |
| `deployment.status()`, `wait_ready` | `Deployment.status()` and `Deployment.wait_ready` of the deploy's receipt (`GET /v3/deployments/{id}`) |
| kill (in (e)) | `docker kill` of one running pod container of the app, on the machine that runs it |
| a pod is ready in the fake runtime | Its container runs and has answered its readiness probe with 200 since it started. It writes `ready200` to its log before the first such answer; the line's Docker timestamp is the moment |
| at that instant | Some instant between the send of the poll's request and the arrival of its answer |
| the v3 commit | The send of the v3 deploy call, which is at or before the commit, so the time is an upper bound. The time from the deploy's answer is reported beside it |
| no v1 container is listed | `docker ps -a` on each of the three machines, started as soon as `wait_ready` returned, shows no container of the v1 generation; the event stream shows none that existed at the return |

## Set-up

Shared fixture `docs/testing/1.2.5/daemon/helpers/shared/`: `cluster.sh up --controllers 3 --workers 0
--ingress m2`, so three controllers, m1 from `nca setup` and m2 joined with `--ingress` (both ingress, as
before). Machine containers with systemd and their own Docker, the fixture's default of 4 CPUs and 4 GiB
limit each (the earlier check gave 2 CPUs and 3 GiB), on one runner. The driver runs on the runner and
talks to the three controllers on port 7400 with the SDK of F.

Pods: busybox `httpd` on port 8080, health `/cgi-bin/health`, `reserved_cpu=0.02`, `max_cpu=0.5`,
`reserved_memory=16Mi`, `max_memory=64Mi`; it exits at once on SIGTERM. `probe=live` always answers 200;
`probe=ready` answers 503 until the container is `READY_AFTER` seconds old. A new version is a new `env`
value (and, in (f), another image tag). "Never ready" is `READY_AFTER=100000000`. The failing app of (d)
runs `sh -c "exit 1"`. The pods answer only health probes: the cap of 0.5 of a core is kept as before.

| Part | Apps |
|---|---|
| (a) | `a`, 3 pods; v2 never ready |
| (b) | `b-held` (1 pod; v1, then v2 and v3 never ready), `b-5s` (1 pod; v1, v2 never ready, v3 ready from 2 s) and `b-first` (1 pod; v2 never ready is the first deploy, v3 ready from 2 s) |
| (c) | `c-ready` (2 pods, stopped after `ready`) and `c-rolling` (2 pods never ready, stopped while a waiter waits) |
| (d) | batch of `d-a` (healthy) and `d-b` (exits 1), 2 pods each; then `d-c` (healthy, 2 pods) by its own deploy |
| (e) | `e01` to `e20`, 2 pods each |
| (f) | `f`, 3 pods; v2 ready from 20 s |

## Seeds of (e)

`random.Random(seed)`, seeds 1 to 20, four seeds at a time. Each seed makes a first deploy and then, in a
shuffled order, three more deploys, one `apps.stop` and two kills, with one `apps.start` at a random place
after the stop, each after a random pause of 0.3 to 18 s. Each deploy draws `READY_AFTER` from 0, 1, 3 s.
The seed draws the controller each operation and each receipt's polls go through. A kill with no running
container of the app waits up to 5 s for one, then is recorded as skipped. All receipts of the seed are
polled every 100 ms until 3 s after the last receipt reached `ready`, `failed` or `stopped` (at most 60 s
after the last operation).

## Bounds and definitions

- A poll is one `Deployment.status()` call; polls of a receipt start every 100 ms (a slow one delays the
  next). The number, the longest gap and the longest window are reported.
- (a): polls go on for at least 660 s from the send of the v2 deploy. 0 polls read `ready`. `wait_ready`
  (timeout 15 min) raises `DeploymentError` with state `failed`.
- (b): for each of the three apps the waiter on v2 was waiting before v3 was sent, raises
  `DeploymentError` with state `superseded`, at most 2.0 s after the send of the v3 deploy. In `b-5s` and
  `b-first` v3 reads `ready`, and after that v2 still reads `superseded` and `wait_ready` on it raises the
  same.
- (c): after the stop, `deployment.status()` and `apps.status(id).state` read `stopped`, and `wait_ready`,
  called when the app has no pod left, raises `DeploymentError` with state `stopped`; the waiter of
  `c-rolling` raises the same. No poll after the stop reads `ready`.
- (d): 0 polls of the batch read `ready` (from its send until 30 s after it first read `failed`), and
  `wait_ready` on it raises. `d-c`: `wait_ready` returns `ready`, no poll reads `failed`, and after its
  first `ready` every poll reads `ready`.
- (e): 0 violations. A violation is a `ready` poll for which no instant of its window had, in every slot 0
  and 1, a container of the receipt's generation that was running and had answered ready.
- (f): 0 violations of the rule of (e) with 3 slots, and 0 `ready` polls sent while a v1 container was
  still running. At the return of `wait_ready`: `apps.pods` lists 3 pods, all of the v2 generation and
  image and ready; no v1 container (above).
- The rule of (e) is also applied to every `ready` poll of the other parts.
- An API call answered `503` that names no leader is sent again for up to 30 s; every retry is counted.
- (b) runs first, when the runner's 1-minute load average is below 8 (wait up to 10 minutes, then run and
  say so). (a), then (c), (d) and (f) side by side, then (e), run during the 11 minutes of (a).

Reported, not judged: an unchanged redeploy of `a`'s v2 during its rollout follows that generation; a
`wait_ready` with a timeout of 30 s on it raises with state `timeout`; for (e), after each kill of a pod
whose receipt read `ready`, the time from the container's death to the send of the first poll that no
longer read `ready`; for (d), the time from the first container of `d-b` (its placement, within the time of
the pull) and from the deploy to the first `failed` poll, with the message. On F "three exits count as a
crash loop only 12 s after placement", so about 12 s is what the product claims there.

## Negative control

`readiness-from-count.patch` on F (one line of `daemon/src/state/deploy.rs`; the earlier patch applies as
written): the deployment reads `ready` when the app's ready pods, of any generation, reach the wanted
count. In its own dispatch: (b) and then (a) for 120 s on a fresh cluster. Expected: (a) has `ready` polls
and `wait_ready` returns instead of raising; the waiters of `b-held` and `b-5s` return `ready` instead of
raising `superseded`. `b-first` has no older pod to count, so this mutant cannot fail it.

## What differs from the earlier check

The 1.2.5 fixture in place of `fleet.sh` and `enroll3.sh` (`nca setup` in place of `nca install` and
`nca init`); a GitHub runner in place of the laptop; the machines' CPU and memory limits above; the wait
for load is at most 10 minutes (was 30) against the same limit of 8; `analyze.py` prints the leader's ID
suffix as it is instead of turning it into a machine number; `beside.py` is new and judges nothing.
`driver.py`, `sampler.py`, `reread.py` and the images are unchanged.
