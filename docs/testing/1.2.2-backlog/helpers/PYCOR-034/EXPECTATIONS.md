# PYCOR-034 expectations (written before the first run, not changed after it)

Record: `Deployment.status()` and `Deployment.wait_ready()` follow the committed generation. Run by `check.py` on a live
cluster of 3 controllers (m1, m2, m4) and a worker (m3), one full run on the product SDK and one run on a copy of the SDK
whose `wait_ready` polls the app's current state (`mutate.py`).

## Names (reading tables of `README.md`, and what they do not cover)

- `DeploymentFailedError`, `SupersededError`, `DeploymentStoppedError` are `DeploymentError` with `.state` `failed`,
  `superseded`, `stopped` (README row). `TimeoutError` of a wait is `DeploymentError` with `.state` `timeout` (README row).
  `DeploymentError` also carries `.deployment_id` and `.targets` (a tuple of `AppStatus`).
- `DeploymentStatus.deployment_id` is the field `DeploymentStatus.id` (wire name `deployment_id`). `AppStatus.id` is the app id.
- `cluster.deploy(...)` returns the `Deployment` (`apps.deploy` is gone). A batch is one `cluster.deploy(a, b)`.
- The README has no row for this record. Not covered by the tables and decided here: "the AppStatus of the apps of that
  deployment only" is read as `status().apps` listing exactly the apps the deployment names; the "tiny images" are the
  fixture's busybox with a command: a start delay of 30 s is `sleep 30` before `httpd`, a crash loop is `exit 1`.
- "In-process test cluster": run on the live cluster (INPROCESS.md).
- Bounds of the record: `wait_ready(timeout="5m")` is the default, used as written for every wait that must end in a
  state; the 30 s start delay is as written. No other bound is invented: every time measured is reported with `uptime`
  beside it. A start delay of D s is a physical lower bound: a deployment must not be `ready` earlier than D s after the
  receipt of its deploy (the process cannot answer sooner).

## Shape of every `status()` read (S1, S2), applied in every case

- S1: `id == deployment.id`, `revision == deployment.revision`, `state` one of `pending rolling_out ready failed
  superseded stopped`, and the ids of `apps` equal the app ids the deployment names (batch: both, in any order; a job,
  webhook or price sheet: none).
- S2: no read with `state == "ready"` is contradicted by the pod list read right after it from the judge (a second
  client on the same controller as the client under test): for each app entry, exactly `desired_pods` ready pods of the
  entry's `generation` and no ready pod of another generation.

## The six cases of PASS

1. `p1` healthy app, 3 pods, 20 s start delay, one other app ready beside it. 1.1 `wait_ready` returns state `ready`.
   1.2 the returned entry has `ready_pods == desired_pods == 3`. 1.3 it returns not earlier than 20.0 s after the deploy
   receipt. 1.4 the judge at return lists 3 ready pods, all of the entry's generation. 1.5 no monitor read says `ready`
   before 20.0 s. 1.6 after 3 s the deployment is `ready` when read through m1, m2 and m4.
2. `p2`: v1 (3 pods, no delay) ready, then v2 whose container exits at once. 2.1 `wait_ready` of v2 raises
   `DeploymentError` with state `failed` (not `timeout`) and `deployment_id` of v2. 2.2 no `status()` read of v2 from the
   deploy until 20 s after the error, and none in 10 further reads over at least 20 s, is `ready`, and after the first
   `failed` every read is `failed`. 2.3 in every judge read (1 s) from the v2 deploy to 20 s after the error, the same 3
   v1 pod ids are listed `ready`. 2.4 every probe through the ingress (m1 and m2 in turn, every 0.5 s, at least 30) in
   that window answers 200.
3. `p3`: v1 ready, v2 with `sleep 30`, v3 (`sleep 5`) deployed right after v2's receipt. 3.1 `wait_ready` of v2 raises
   `DeploymentError` state `superseded` and `deployment_id` of v2, before the `wait_ready` of v3 returns. 3.2 `wait_ready`
   of v3 returns `ready`, `ready_pods == desired_pods == 3`, not earlier than 5.0 s after v3's receipt, 3 ready pods of the
   entry's generation at the judge. 3.3 `status()` of v2 is `superseded` in 10 reads over at least 10 s after v3 is
   ready, and no read of v2 at any time is `ready`. 3.4 v3's generation is higher than v2's.
   Extra 3b (rollback) and 3c (restart) replace a rolling v2 the same way: v2 raises `superseded` before the
   replacement is ready, v2 reads `superseded` 10 times and never `ready`, the replacement returns `ready` (3c: not earlier
   than 30.0 s after the restart).
4. `p4`: app with `sleep 30`, 3 pods; `wait_ready` blocked, `apps.stop` 5 s after the deploy. 4.1 `wait_ready` raises
   `DeploymentError` state `stopped`, after the stop call. 4.2 `status()` is `stopped` in 10 reads over at least 10 s and
   never `ready`. 4.3 `apps.status` reads `stopped` with 0 ready pods. 4.4 after `apps.start`, until the judge lists 3
   ready pods and 10 s more, no read of the earlier deployment is `ready` (v3.md: "Restarting a stopped activation
   cannot make its earlier deployment ready").
5. A third app `u` (crash loop, deployed alone, its wait raises `failed`) crash-loops for the whole case. 5.1 a batch of
   good `g` (2 pods, `sleep 5`) and crash-looping `b` (2 pods): `wait_ready` raises `DeploymentError` state `failed`, the
   message contains the id of `b` and not the id of `g`, `targets` name both apps, and no read of the batch is `ready`.
   5.2 a batch of one new good app `h` alone (2 pods, `sleep 5`): returns `ready`, entries are `h` only, 2 of 2 ready, not
   earlier than 5.0 s after the receipt, and at that moment the judge lists no ready pod of `b` or `u`, and for each of
   them either `apps.status` is `failed` or one of its pods is `failed` (still crash-looping). 5.1b at least 10 reads of
   the batch and none is `ready`. 5.3 `g` deployed again alone and unchanged: action `unchanged`, `wait_ready` returns `ready` with the
   entry `g` only, while `b` and `u` still have no ready pod.
6. `p6`: 3 pods, `sleep 20`; an identical deploy 1 s after the first, while it rolls out. 6.1 the second receipt has action
   `unchanged` and the revision of the first. 6.2 its `wait_ready` returns `ready` with `ready_pods == desired_pods == 3`,
   not earlier than 20.0 s after the first receipt, with the generation of the first and 3 ready pods of it at the
   judge, and no read of it is `ready` before that. 6.3 the wait of the first also returns `ready`. 6.4 a third identical
   deploy after convergence has action `unchanged` and its `wait_ready` returns `ready`.

## Read in every case

- X: 3 s after the last wait of the case (0 s where noted in `check.py`), the deployment reads the same state (`ready`,
  `failed`, `superseded`, `stopped`) through m1, m2 and m4 (raw `GET /v3/deployments/{id}`) as through the client.
- 6.2b: no monitor read of the second deployment of case 6 is `ready` before 20.0 s after the first receipt.

## Extras (sentences of the SPEC the six cases do not name)

- 7: a scheduled job, a webhook and a price sheet each: `wait_ready` returns `ready` with no app entries.
- 8: `wait_ready(timeout="3s")` on an app with `sleep 30` raises `DeploymentError` state `timeout`, not earlier than 3.0 s
  and within 10 s, with the deployment id; the rollout is not stopped by it: a later `wait_ready` returns `ready`.

## Negative control

The same `check.py` on a copy of the SDK whose `wait_ready` computes the state from `apps.status` of the deployment's
apps (ready when each app is `ready`, `failed` or `stopped` when one is), never reads the deployment's own state.
Predicted: 3.1 fails (v2's wait returns `ready` when v3 is ready); 3b and 3c fail the same way; the others may or may
not, they are reported as they come. The control is run once.

## Verdict rule

Every expectation above is judged by the check and printed as `PASS` or `FAIL`; a harness error (an exception outside an
expectation) is printed as `ERROR`. A failed expectation is reported as it is, never loosened.
