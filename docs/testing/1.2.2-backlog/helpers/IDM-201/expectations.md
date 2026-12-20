# IDM-201: expectations, written before the first run

Record (frozen text): `python3 ~/nca123/bin/show.py IDM-201`. Product: daemon binary `~/nca123/rel/nca-9aa443fe` (sha256 starts `b39d8312`), Python SDK of this clone (`9aa443fe`), admin API v3. Nothing below was changed after the first run.

## How the names are read (the README table, and what it does not list)

| The record says | Read as | Source |
|---|---|---|
| `apps.deploy(app)`, `cluster.deploy(*apps)` | `cluster.deploy(App(...))`, `cluster.deploy(App, App, ...)` | README table, `cluster.py` |
| `crons.deploy(cron)` | `cluster.deploy(Job(...))`, a manual `Job` and a scheduled `Job(schedule=...)` | README table |
| `connections.deploy(conn)` | `cluster.deploy` of an app with `connects_to=[target]` (the connections collection is gone) | README table, `docs/api/v3.md` |
| `nca app deploy -f` | `nca deploy -f FILE` (`nca app` has no `deploy`; the file is a v3 batch `{"resources":[{"kind":"app","spec":{...}}]}`, `nca --help`, `docs/api/v3.md` line 526) | CLI help |
| `apps.history()` | `cluster.apps.history(id)`: list of `Revision`, `.id` = cluster revision of the commit | `_apps.py` |
| "cluster revision" | `cluster.status().revision`; `Deployment.revision` is the raw `revision` of the answer | `_deployment.py` |
| "generation" | `apps.status(id).generation`, `Pod.generation`, and `generation` of the app entry in `GET /v3/deployments/{id}` | `docs/api/v2.md` 10.2 |
| "fake runtime start and stop counters" | Docker events of the inner Docker of each machine (container `create`, `start`, `die`, `kill`, `stop`, `destroy`, `restart`, `pause`, `unpause`, `oom`) | `INPROCESS.md` |
| "the registry pull count" | lines of the fixture registry's log (`docker logs <prefix>-registry`) whose request URI is `/v2/.../manifests/...` or `/v2/.../blobs/...`, any method | the registry's access log |
| "in-process 3-controller cluster, fake runtime", "20 seeds" | The live cluster: 3 controllers (m1, m2, m4) and a worker (m3). A seed is `random.Random(seed)` and picks the controller of each client, the order of calls and the start jitter of racing calls. | `INPROCESS.md` |
| "no event" | `GET /v3/events`, no type filter, from cursor 0, every page: the list (ids) before equals the list after | |
| "does not touch runtime state" | every container of the four machines: id, `State.StartedAt`, `RestartCount`, status, before and after; no lifecycle event in Docker's event stream of any machine in the window | |

### `expected_revision` on 1.2 (read before the run)

What 1.2 removed: the global precondition of a deploy. `plans/1.2.0/cluster.md` "Apply one change" item 4: "Direct deploy uses the same validation with no user-supplied precondition ... Drop global `expected_revision`" and `docs/api/v3.md` ("Send `If-Match` with a resource's version on removal or rollback"). Direct deploy (`POST /v3/deploy`) reads no `If-Match` (`daemon/src/api/v2/batch.rs`); the evidence of PYCOR-010 and PYEDGE-005 shows `cluster.deploy(..., expected_revision=r)` raises `TypeError` before any request and a body field `expected_revision` is refused (`unknown field`). The version-guarded form of 1.2 is a reviewed preview (`cluster.deploy(..., dry_run=True)`, then `cluster.deploy(preview)`), refused with `ConflictError` when it is no longer current; for removal and rollback it is the resource's own `version` (`if_version`, `If-Match`).

How the sentences of the record read under that:

- "with a matching `expected_revision` (the cluster revision ...)": a preview of the identical declaration, committed while the declaration is current: `unchanged`, `changes == []`, the current revision, nothing added. (E1)
- "a stale one is `conflict`": a preview made of the identical declaration, then another client changes the same app, then the preview is committed: `ConflictError`, nothing committed: revision, history and generation as the other client left them. (E2)
- "a client that read the cluster before the identical deploy can still deploy with the `expected_revision` it read": a client that made its preview, and read the app's `version` and the cluster revision, before another client's identical deploy, commits that preview afterwards (`unchanged`, revision as read) and calls `apps.rollback(id, revision_equal_to_current, if_version=version_read_before)` without `ConflictError`, because the identical deploy changed neither the cluster revision nor the app's `version`. (E3)
- The literal call `cluster.deploy(app, expected_revision=r)` and `if_version=r` raise `TypeError` with 0 requests. (E4, as in PYCOR-010)

I record, not judge: whether a preview stays valid when only an unrelated app is deployed in between (v3.md: "Changes to reviewed inputs or ownership cause a conflict").

## Definitions fixed before the run

- "Unchanged call": `Deployment.action == "unchanged"`, `Deployment.changes == []`, and the raw answer of the daemon (captured below the SDK, one per call) has `action == "unchanged"`, `changes == []`, and the same `id`, `kind`, `resource_id`, `app_id` and `revision` as the object.
- "Current revision": `cluster.status().revision` read right before the block of calls, when no other write runs in the block. A call is judged against it.
- "Equal snapshot": equal cluster revision, equal `apps.history` ids of every app, equal generation of every app, equal pod ids and pod generations, equal job `version` and `incarnation` and run counts, equal list of event ids (all pages), equal inventory of containers (id, `StartedAt`, `RestartCount`, status) on the four machines, equal count of registry requests for manifests and blobs.
- A race "really overlaps" when the latest start of the 8 calls is before the earliest end (`max(t_start) < min(t_end)`, monotonic clock, recorded per client).

## Parts and expectations

Base declaration: `App` with image `<subnet>.29:5000/live/busybox:stable`, `httpd -f -p 8080 -h /tmp`, `reserved_cpu` 0.05, `reserved_memory` 16Mi, `stop_timeout` 1s, `scale=1`, a unique id per app (tag `i2`).

**Part 1 (the 300 calls).** 20 apps `i2-a01`..`i2-a20` (a17..a20 have `connects_to=[a01..a04]`, the `connections.deploy` form), 4 jobs `i2-j1..j4` (j1, j2 manual, j3, j4 scheduled `0 3 * * *`; j2 and j4 with `connects_to`), one mover app `i2-mv` (`scale=0`, env `V`). Each deployed once by `cluster.deploy`, ready, settled for 15 s, then the base snapshot.
- 1a: 20 apps x 3 controllers x 5 = 300 calls of `cluster.deploy(App)` and 4 jobs x 3 x 5 = 60 calls of `cluster.deploy(Job)`, shuffled by `Random(1)`, sequential, no other writer. Expected: 360 of 360 unchanged calls with revision = the base revision; snapshot after equal to the base; 0 container lifecycle events in Docker on each of the 4 machines; 0 registry requests for manifests or blobs; no event.
- 1b (after another app moved the revision): 5 rounds. Round: `cluster.deploy` of `i2-mv` with a new `V` (`updated`, revision R+1, `i2-mv` generation up, no pod because `scale=0`), then 60 calls (20 apps x 3 controllers, `Random(2+round)`, calls to the apps only). Expected: 300 of 300 unchanged calls, each with `revision == R+1 == status().revision`, which is higher than the revision at which the app was created; after each round the snapshot equals the one right after the mover's deploy (revision R+1, no event beyond the mover's), histories and generations of the 20 apps as in the base; no container lifecycle event; no registry request.
- 1c (after a leader restart): `systemctl restart nca` on the leader's machine; wait until all 3 controllers name a leader and have a quorum; settle 30 s; new base snapshot; then the 360 calls of 1a with `Random(3)`. Expected as 1a. Also compared with the base of 1a: histories, generations, pod ids and container inventory equal (the restart changes none of them).
- Each unchanged call is also read as a deploy through each controller; the controller of each call is recorded; the leader is named.

**Part 2 (20 seeds, 8 clients, one new app).** Seed `s` in 1..20: 8 clients (own `Cluster` each, warmed with `status()`), controllers assigned by `Random(s)` over m1, m2, m4 (every controller at least twice), start jitter `Random(s)` 0 to 4 ms after a barrier, app `i2-r<s>` with `scale=1`. Expected per seed: 1 `created` and 7 `unchanged`, no exception; the 8 raw answers carry one revision = revision before + 1 = revision after; the 7 unchanged have `changes == []`; the 8 intervals overlap; `apps.history` has 1 entry through each of the 3 controllers; generation 1 through each; every receipt's deployment names generation 1; 1 pod; events of the app: 1 `app.created`, 0 `app.updated`, 1 `pod.scheduled`; Docker: exactly 1 container `create` and 1 `start` for the app in the whole cluster, no `die`, `kill`, `stop`, `destroy`. The app is removed after the reads and its container must be gone.

**Part 3 (20 seeds, 8 clients, a batch of 5 apps).** As part 2 with `cluster.deploy(a, b, c, d, e)`, ids `i2-b<s>a..e`, `scale=1`. Expected per seed: 1 `created`, 7 `unchanged` (kind `batch`), receipts have one revision = before + 1 = after (one revision for the five apps), the 7 `changes == []`; each of the 5 apps: history 1 through each controller, generation 1, 1 pod; events: 5 `app.created`, 0 `app.updated`, 5 `pod.scheduled`; Docker: 5 `create` and 5 `start`, no stop-like event.

**Part 4 (a pod killed or removed, then an identical deploy).** App `i2-k`, `scale=2`, ready. Three rounds through m1, m2, m4: round 1 and 2 `docker kill` of the container of slot 0 on its machine, round 3 `docker rm -f` of it; the identical deploy is sent at once after. Expected per round: the deploy is `unchanged`, `changes == []`, revision as before, 0 `app.updated`; slot 0 is running again (a container of the slot with a start time after the kill, `ready` pod) and `apps.status` is ready with 2 ready pods within 30 s of the kill; the container of slot 1 is untouched (same id and start time); generation and history unchanged.

**Part 5 (identical deploy during a rollout).** App `i2-p`, `scale=2`, ready at generation 1; then an update whose command is `sh -c "exec sleep 3600"` with `port=8080` and `health="/"` (the new pods never become ready, so the rollout stays in progress for the whole check) gives generation 2. Premise: after 20 s the app state is `rolling_out` or `pending` and the deployment of the update is not `ready`. Then the identical update is deployed once through each of m1, m2, m4, then by 8 concurrent clients. Expected: 11 of 11 `unchanged`, `changes == []`, revision as after the update; the deployment of each receipt (`GET /v3/deployments/{id}`) names generation 2 for the app, the app's generation stays 2, history length as after the update, no `app.updated` and no `pod.scheduled` of a third generation, the set of containers of the app equal to the set before the 11 calls.

**Part 6 (live, 2 apps of 5 pods).** Apps `i2-s1`, `i2-s2`, `scale=5`, 10 pods. First deploy through `nca deploy -f` with a minimal file (defaults omitted). Wait ready, settle 15 s, snapshot. Then: 3 deploys through the SDK (declarations as `to_dict()`, all defaults written out), 3 through `nca deploy -f` with the minimal file, 1 through `nca deploy -f` with every object's keys in reversed order (also the `resources` order), 1 through `nca deploy -f` with every default written out. Expected: 8 of 8 `unchanged` with `changes == []` (CLI: the raw JSON answer), revision as at the first deploy; `apps.history` length 1 for both; container ids, `StartedAt`, `RestartCount` of the 10 pods and all other containers unchanged; 0 container lifecycle events in Docker; 0 registry requests; no event at all after the settle (event list equal); generation 1.
Then E1 to E4 above on `i2-s1`; then on `i2-s2`: a label change (`updated`, no restart, history 2), the label back (`updated`, history 3, content equal to history entry 1), `apps.rollback(id, <id of entry 1>)`: expected `unchanged`, no revision, history 3, containers unchanged (no restart); then the identical deploy of the current declaration: `unchanged`, adds nothing (revision, history, events, containers).

## Negative control

Build `mut-IDM-201`: `helpers/IDM-201/increment-generation.patch` makes the unchanged branch of `commit()` in `daemon/src/state/deploy.rs` call `bump_pod` for every pod row of the app, so each identical deploy starts a new generation (still reports `unchanged`). The same `check.py` runs part 1 (and parts 4 and 5 where time allows) against it. Expected: part 1a fails (generation of the apps above the base, pod ids and containers replaced, Docker `create`/`start`/`die` events, events `pod.scheduled`), as the record names it ("fails (1)").

## Load and time

`uptime` at the start and end of every run is written into the run log. No bound of this record is a time except part 4 (30 s) and the settle times; a missed bound is reported with the load.

## Control run as it is run (written before the control run)

`check.py --control --parts 1,5` on the cluster of `mut-IDM-201`: 1a stops after the first 40 calls of the seeded order (the mutant starts a new rollout for each call, 360 calls would start up to 360 rollouts of 20 apps on a shared laptop; only a count is cut, no sentence), 1b is one round, 1c is not run, part 5 runs whole. The mutant still answers `unchanged` with the base revision, because it changes the generation and not the answer. Predicted: in 1a the 40 calls pass the per-call checks (action, changes, revision), and the checks of the snapshot fail: generations above the base, new pod ids, container ids, start times and Docker `create`/`start`/`die` events (and the event list: `pod.scheduled`); 1b fails the same way; part 5 fails the generation (2 grows) and the containers.
