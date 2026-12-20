# COR-043 expectations (written before any run)

Record: "App generation numbers are never reused". Product: `nca-99c364ed` (sha256 starts `92e7d313`), source quoted from commit `99c364ed`. Cluster: prefix `nca-bl-cor043`, subnet `172.31.251`, controllers m1, m2, m4 (3 voters), worker m3.

## Take-over: what changed from the text below (written before any counted run)

The first sections below were written against `99c364ed`. The record is run on `nca-468cc045` (sha256 starts `d64b67a9`), built from `468cc045`. Every statement of the expectations stays as written; only these things change:

1. The product binary is `~/nca123/rel/nca-468cc045` and the source is quoted from `468cc045`; the mutant is built from `468cc045` (`~/nca123/bin/mutant <patch> ~/nca123/rel/mut-COR-043 468cc045`). The `99c364ed` text below is history.
2. Source lines, re-read at `468cc045`: `MAIN_POD` is `state/deploy.rs:44` (was 43); the arm "pod row absent" with the mark is `state/deploy.rs:1781` (was 1780; the G22 comment is at 1780); `raise_pod_generation_mark` in the deploy path `:1825`, `bump_pod` for a changed secret set `:1832`; `restart` `:2204` (calls `blueprint::restart` at `:2215`, `:2229`); `rollback_app` `:1963`; `remove_app` `:2141`. `state/blueprint.rs` (`container_view` `:352`, `bump_pod` `:414`, `raise_pod_generation_mark` `:424`, `:468`, `:587`, `roll_out_secret` `:1292`, `restart` `:1423`) and `state/db.rs` (`:239`, `:243`) are byte-identical in both commits; the label is still written at `machine/reconciler.rs:532`. The diff of `deploy.rs` between the two commits touches only a module comment, the wording of two error texts (`check_version`, `referrers`) and nothing in the numbering of generations; the diff of `reconciler.rs` adds a pod guard call and nothing else. So the model M below is unchanged.
3. The patch is the same one-line patch (it applies at `468cc045` with an offset of 1 line).
4. The clone is merged with `468cc045` (the SDK and the shared helpers match the binary).
5. An earlier run of the whole check on `99c364ed` exists in the clone's `.run/` and under an untracked asset folder; it is not used as evidence and is not committed. All numbers in the note come from the run on `468cc045`.

6. (Added after the product run and the first control run, before the control rerun.) The first control run (all parts, `mut-COR-043` built from `468cc045`) ran part S to its end (S1 fails 586 times, S2 250 times, S4 250 times, S3 and the rest as the table below) and then ended with an uncaught `DeploymentError` in part L: `d.wait_ready(timeout="3m")` of the first re-deploy of `web` raised (deployment not ready within 3 min, state `rolling_out`), so L2, L3, L4, L5, R, X1 and X2 produced no line in the control. That is a fault of the harness (an exception ended the script), not a result. The change of `check.py`, which touches only exception paths and the new check `L waits` (no expectation, bound or count changes): `wait_ready` in parts L and L5 goes through `ready_or_note`, which records a deployment that does not become ready and goes on; the part loop of `main` turns an exception of a part into one failed check `<part> ... the part ran to its end` and runs the next part; one new required check `L waits` (every deployment of L and L5 became ready within 3 min; true for the product, whose run raised nothing). The product run used the script without these lines; on the product no changed line is reached (it raised nothing), and the result of its run stays as measured. The control is rerun once on a fresh cluster with `PARTS=L,R,X1,X2` (part S of the first control run is kept as it is, its raw data is in `assets/COR-043/mutant/`); the rerun data is in `assets/COR-043/mutant/rerun/`. Expected, unchanged from the Negative control section: L2 and L3 fail; with the mutant the re-deployed `web` may also never become ready (the reason is read from `db.rs:298`: an allocation at a generation at or below `pod_retired/<app>/main` is treated as deleted, and the retired mark is 3 after the first removal), which `L waits` and the labels then show.

## How the daemon numbers a generation (read from `99c364ed` before writing these)

- The generation of an app is the generation of its pod row `(pod, <app>, main)` (`MAIN_POD`, `state/deploy.rs:43`). `AppStatus.generation` is that row's generation (`state/deploy.rs:411`, `:484`), `Pod.generation` and the container label `nca.generation` are the generation of the allocation of the pod (`machine/reconciler.rs:532`).
- The daemon keeps, per `(app, pod)`, the highest generation the pod ever had: `state_meta` key `pod_generation/<app>/main` (`state/db.rs:239` `pod_generation_mark`, `:243` `raise_pod_generation_mark`). Every bump raises it (`state/deploy.rs:1824`, `state/blueprint.rs:424`), and deleting the pod raises it to the row's generation before the row goes (`state/blueprint.rs:587`). It is not deleted with the app.
- A deploy of an id without a pod row starts at `mark + 1` (`state/deploy.rs:1780`, comment "G22: a pod created again starts above every generation the name had"). A deploy of an existing app is `row.generation + 1` when the container view of the pod (`blueprint::container_view`: the pod without `replicas`, `autoscaling`, `stopped`, `image_credentials`) differs, else the same generation (`:1771-1777`).
- Restart (`state/deploy.rs:2190`, `blueprint::restart` `:1423`) and a rolled-out secret (`blueprint::roll_out_secret` `:1290`, called from `put_secret`) both call `bump_pod` (`blueprint.rs:414`): `row.generation + 1`, for every pod row of the app. The bump does not look at `replicas`, so at `scale=0` (a pod row with `replicas` 0) a restart and a rotated secret also make a new generation. This is the reason I expect no gap at `scale=0`; it is a reading of the code, and the check observes it (expectation M).
- Rollback (`state/deploy.rs:1962`) commits the old declaration as a new revision through the same deploy path: a new generation when the container view of the revision differs from the current one, else none.
- Removal (`state/deploy.rs:2149`): deletes the pod rows (raising the mark) and the declaration; the history `revision_v2` is kept.
- So every new generation is `max generation the id ever had + 1`, with the mark equal to that maximum while the id exists and after it was removed.

## Reading of the record

| The record says | Done here |
|---|---|
| "Simulated cluster: 3 nodes, 100 seeds of 30 random deploys, updates, restarts, rollbacks, removals and re-deploys of 3 app ids" | The repository has no such simulator. The same 100 seeds of 30 operations on 3 app ids run on the LIVE cluster, 3 controllers, `scale=0` (part S). It is a stronger setting than a simulation (the real daemon, Raft, SQLite state, 3 controllers), and it replaces the simulation. |
| "secret rotation" | A second `cluster.secrets.set` of the secret that the app references with a new value (SEC-022 reading: `secrets.rotate` is gone). |
| "deploy", "re-deploy" | `cluster.deploy(App(...))` (`apps.deploy` is `cluster.deploy`). |
| "status report (`AppStatus.generation`, `Pod.generation`)" | `apps.status(id).generation`, `apps.pods(id)[i].generation`. |
| "the sequence of generations seen for each id is strictly increasing" | Definition 1 below. |
| "app `web`", "updates", "the same declaration" | Part L, below. |

Nothing else of the reading table applies. The 1.1 names `apps.deploy` and `Handler` are not used.

## Definitions (fixed before the run)

- For an id, `seen` is the list of generations read after each operation (API through the 3 controllers, stored rows of the 3 controllers; absent is `None`). `M(id)` is the highest generation read so far for the id, by any means, including the stored mark.
- Definition 1 ("strictly increasing"): reading the values of `seen` in order and skipping `None` and repeats of the previous non-`None` value, every value is greater than `M` of all values before it. Equivalent: no generation value of an id appears again after a different value of that id was read, also across a removal and a deploy again.
- "Converged": after an operation returns, the stored pod row of the 3 controllers is equal for all 3 ids, within 10 s (polled every 0.1 s). A controller that is stopped on purpose (part X1) is left out until it is started again.
- An operation counts as having "no new generation" when the generation read after it equals the generation read before it.

## Part S: 100 seeds x 30 operations, `scale=0`, live

Setup: seed `s` in 1..100, ids `c43s<seed:03d>a`, `c43s<seed:03d>b`, `c43s<seed:03d>c` (fresh in every seed, so no id has history from another seed), one secret per id `c43s<seed>x-sec` created before the first operation, `scale=0`, image `<registry>/live/busybox:stable`, `port=None`, `reserved_cpu=0.1`, `reserved_memory="32Mi"`, env `V=<token>` and `S=Secret(<secret>)`. The declaration of an id is `base` (`V=base`) or an update (`V=<fresh token>`). `random.Random(seed)` draws, for each of the 30 operations, an id (uniform) and an operation by weight: deploy 3, update 3, restart 2, rollback 2, rotate 2, remove 3. The operation `n` (0-based) is sent to controller `(seed + n) mod 3` of `[m1, m2, m4]` (to the three controllers in turn). Operations:

- deploy: the `base` declaration of the id. update: the declaration with a fresh token `V`. restart: `apps.restart`. rollback: `apps.rollback(id, r)` with `r` drawn uniformly from `apps.history(id)` (also revisions of an earlier incarnation; the id without any history: the operation is skipped and counted). rotate: `secrets.set(secret of the id, fresh random value)`. remove: `apps.remove`.
- At the end of a seed the apps and secrets are removed (not judged).

Model of the effect (expectation M, derived from the code above), for the id before the operation present with generation `g` and token `t`, or absent with highest generation `m`:

| Operation | Id present | Id absent |
|---|---|---|
| deploy `base` | `t == base`: no new generation (`unchanged`); else `g+1` | created at `m+1` (1 for an id never deployed) |
| update | `g+1` (the token is fresh) | created at `m+1` |
| restart | `g+1` | refused (`not_found`), nothing changes |
| rollback to revision `r` | `g+1` when the token of `r` differs from `t`, else no new generation; a refusal by the daemon is recorded as such | refused, nothing changes |
| rotate | `g+1` (every declaration references the secret) | no new generation (the secret changes only) |
| remove | absent afterwards, the mark stays `g` | nothing changes |

Required (each counted per id and per seed, 300 ids):

- S1 (the record): Definition 1 holds for every id of every seed, on the API reads and on the stored rows. Zero violations.
- S2: every re-deploy of a removed id (deploy or update on an absent id with `m >= 1`) reads exactly `m+1` on the API of the controller that took the write and on the stored rows of the 3 controllers.
- S3: after every operation, the API generation of the id read through each of the 3 controllers (`apps.status`, `NotFoundError` for an absent app) equals the stored pod row of that controller and of the others, once converged; the stored mark `pod_generation/<id>/main` on every controller equals `M(id)` as soon as the id was deployed once, also while it is absent.
- S4: model M: the generation read after every operation is the one the table gives. The number of operations that differ from the table is reported as it is; each is a finding on this model (a mismatch of M with S1 holding is not a failure of the record, it is a note on the daemon's rules).
- S5: the `deployment` table of the 3 controllers (`targets` generations of the id, by `seq`) never goes down for an id (read at the end of each seed; informational, not required).
- S6: the 3 controllers' stored rows and marks of the 3 ids are equal at the end of each seed, within 10 s.

## Part L: containers, the record's own sequence

App `web` (fresh id), `scale=2`, portless, `sh -c` loop with `trap "exit 0" TERM`, `stop_timeout="2s"`, env `V` and the secret reference as above. A recorder `docker events --filter type=container --filter event=create` runs inside each of the 4 machine containers from before the first deploy to the end and keeps the `nca.alloc`, `nca.generation` and `nca.allocated_at` labels of every container created. After each step `docker ps -a` with the labels is read on the 4 machines.

Steps: deploy `web` (generation `g`), update twice (`g+1`, `g+2`), each time wait for `ready` with 2 ready pods; remove (every container of `web` gone on all machines within 60 s); deploy again with the same declaration (the last one) and wait for ready; remove; deploy once more; wait for ready.

- L1: the generation after the 3 first steps is `g, g+1, g+2` with `g = 1` for the fresh id (API, stored on 3 controllers, and `Pod.generation` of both pods).
- L2: after the first re-deploy the generation (API, stored, `Pod.generation` of each pod) is above `g+2`, and the `nca.generation` label of every container created for the id after the removal is above `g+2` (`g+3` expected from the code).
- L3: after the second removal and deploy the generation and every new container's label are above the first re-deploy's (`g+4` expected).
- L4: over all containers created for `web`, ordered by creation time, the label never goes down and no label of an earlier incarnation reappears (Definition 1 applied to the labels). Every running container's label equals `AppStatus.generation` at the time of the snapshot, and the number of running containers after each ready is 2.

- L5 (added before any counted run, after throwaway rehearsals of the harness on a cluster that was then rebuilt): a second app `web2` (`scale=2`, real pods) goes through deploy, update, restart, a rotated secret (`secrets.set` with a new value), rollback to the first revision, removal and deploy again. Expected generations on API, on the 3 stored rows, on every `Pod.generation` and on the labels of the 2 running containers: 1, 2, 3, 4, 5, 6 (each a new generation, `max + 1`). L5b: the containers created for `web2`, by creation time, follow Definition 1 on `nca.generation`. This covers restart, rotation and rollback with real pods in a fixed order, besides the random seeds of part R.

## Part R: real pods, smaller number of seeds

The same generator, 5 seeds (ids `c43r<seed>a/b/c`, seeds 1..5), 30 operations, `scale=1` (one real pod per app, `stop_timeout="2s"`), same models as S with the same table (the state is read after the pod is `ready` again: `ready_pods` 1 and every `Pod.generation` equal to `AppStatus.generation`, at most 60 s, after a removal: no container of the id on any machine, at most 60 s). The part exists for the operations that, in the instruction, might make no new generation at `scale=0`. If S shows they do, R still observes them with a real pod.

- R1: S1 and S3 hold on the API and stored state, with the labels: every container created for an id (recorded by the events of part L, started for the whole of R) carries a generation above every label of the same id created earlier unless it is a replacement of the same generation in the same incarnation (same value), and no value returns after another was seen.
- R2: model M for the generation read after each operation, as in S4 (reported, not a required check of the record).

## Part X1: leader change in the middle

5 seeds (1001..1005) of 30 operations as in S (`scale=0`). Before operation 8 the leader (`cluster status`) is stopped with `systemctl stop nca` in its machine container; the operations 8 to 21 go to the two controllers that remain, in turn; a new leader (another `leader_id`) is read within 30 s, else it is reported. Before operation 22 the stopped daemon is started again and converged (10 s after its API answers, 60 s at most). An operation that fails with a transient error because of the election is retried once by the harness; if it still fails, its outcome is read from the state and the operation has no model prediction (counted).

- X1a: a different controller leads after the stop. X1b: S1 and S3 hold in all 5 seeds, the restarted controller included once it is converged.

## Part X2: a daemon restart between the removal and the new deploy

6 rounds (ids `c43x1`..`c43x6`), `scale=0`: deploy (1), update (2), update (3), remove, restart of the daemons (rounds 1-3: all 3 controllers at once with `systemctl restart nca`; rounds 4-6: the leader only), wait for the API on all 3 controllers and for convergence, read the stored mark, deploy the same declaration, remove, restart again as in the round, deploy once more.

- X2a: the stored mark `pod_generation/<id>/main` is 3 before the first removal restart and after it on all 3 controllers; the deploy after the restart reads 4, and after the second restart, 5, on API and stored state of all 3 controllers.

- X2b (the harness checks its own premise): every restart replaced the daemon's process, read as `systemctl show -p MainPID nca` before and after on each restarted controller (24 daemon restarts in all: rounds 1-3 restart 3 daemons twice, rounds 4-6 restart the leader twice), and the 3 APIs answer and name a leader afterwards.

## Negative control

Patch `helpers/COR-043/redeploy-gen1.patch`, one line in `daemon/src/state/deploy.rs:1780`: the arm "pod row absent" gives `(1, true)` instead of `(db::pod_generation_mark(c, id, MAIN_POD)? + 1, true)`, so a re-deployed app starts at generation 1. Built with `~/nca123/bin/mutant <patch> ~/nca123/rel/mut-COR-043 99c364ed`. The same check (all parts) on a fresh cluster with this build. Expected: S1 fails (the generation of a re-deployed id is 1, a value seen before), S2 fails, L2 and L3 fail (the containers of the re-deploy carry label 1), X2a fails. First deploys of fresh ids are generation 1 in both builds, so those lines do not differ. If the control passes S1, the check is unable to see the record and the control is reported as failed.

## What this run does not cover (named before the run)

No simulated cluster (replaced by part S). No fault injection beyond X1 and X2 (no partition, no disk fault, no restore from a backup, no machine added or removed between a removal and a deploy). The `nca.generation` label is read only in L and R. No autoscaled app, no job, no stopped app (`stop` and `start`) in the random operations, only the 6 operations listed.

## Rerun

    export LIVE_PREFIX=nca-bl-cor043 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t NCA_BIN=$HOME/nca123/rel/nca-468cc045
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    bash docs/testing/1.2.2-backlog/helpers/COR-043/run.sh OUT_DIR
