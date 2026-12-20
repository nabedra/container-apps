# COR-029: expectations, written before the first counted run

Record (frozen text): `python3 ~/nca123/bin/show.py COR-029`. Product: daemon binary `~/nca123/rel/nca-2b0f1eaa` (sha256 starts `98e439d5`), Python SDK of this clone, admin API v3. `daemon/src` of the branch equals `2b0f1eaa`. Nothing below is changed after the first counted run; a harness fault found in a pilot is fixed in the check without touching a number or a definition here.

## What the record asks (the record is binding; an earlier reading is checked against it)

"Simulated cluster of 3 nodes, 20 seeds, one client; the fake container runtime takes 5 s to start a container. Deploy 5 different declarations of one app in sequence." The earlier reading ("3 nodes in sim; a fake runtime with a 5 s container start; 5 deploys x 20 seeds") agrees with the record: 20 seeds, 5 declarations per seed (100 calls), 3 controllers, one client, a 5 s container start. The record has no negative control of its own and no other count.

## How the names are read (README table, and what it does not list)

| The record says | Read as | Source |
|---|---|---|
| `cluster.apps.deploy(app)` | `cluster.deploy(App(...))` | README table |
| `nca app deploy -f FILE`, `PUT /v2/apps/{app_id}` | `nca deploy -f FILE` / `POST /v3/deploy` with one `app` resource. The table maps `apps.deploy`, and `/v2` to `/v3`; it does not name `PUT /v2/apps/{id}` (v3 has no such route) nor `nca app deploy` (`nca app` has no `deploy`). The check uses the SDK call only (`POST /v3/deploy`); the CLI is not exercised | `docs/api/v3.md` line 15 and 526, `nca --help` |
| "cluster revision", `Deployment.revision` | `cluster.status().revision`; `Deployment.revision` is "the cluster revision after the commit" (`_deployment.py`) | SDK docstring |
| `apps.history(app_id)`, "id, created_at and spec", "the resolved image digests" | `Revision.id` (the cluster revision of the commit), `created_at`, `spec`, `resolved_images` (`status.py`, class `Revision`), `GET /v3/apps/{id}/history` | `v2.md` 10.3 kept by `v3.md` |
| "the leader's time" | `Revision.created_at`. All machines are Docker containers on one host and share its clock, so the leader's clock is the host's `time.time()` | fixture |
| "the apps list" | `cluster.apps.list()` (`GET /v3/apps`) | |
| "secret references only" | an `env` value `Secret("name")`; the history spec holds `{"secret": "name"}` and the value appears in no history entry | `v3.md` line 299 |
| "simulated cluster of 3 nodes", "fake container runtime takes 5 s to start a container", "20 seeds, one client" | The live cluster of the fixture: 3 controllers m1, m2, m4 (3 voters) and a worker m3. A seed is `random.Random(seed)`. The 5 s start is a real container whose command sleeps 5 s before it serves, so that its health check passes 5 s or more after the container starts. Not covered by any table: how a fake runtime's start time is emulated (`briefs/INPROCESS.md` names the counters, not the delay), so this reading is mine. | `INPROCESS.md` |
| "the client may disconnect" | not tested here, see "Left out" | |

Left out: no sentence of this record is about `usage.query`, `usage.costs`, prices or price sheets, so none is left out for release 1.2.3.

## Fixture, fixed before the run

- Image `<subnet>.29:5000/live/busybox:stable` (the fixture registry), no pull of anything else.
- Seed `s` (1 to 20): app id `c29-s{s:02d}` (new, never existing before), `Random(s)` picks everything below. Each seed runs in sequence and nothing else writes to the cluster while it runs, so that the cluster revision moves only through the client. Between seeds the app is removed (outside the counted window) and its pods are waited gone.
- A secret `c29-s{s:02d}` is set before the seed's first read of the base revision; its value is a random marker of 24 hex digits that is never printed or stored in a log.
- The 5 declarations `D1..D5` (`App`): `command = ["sh", "-c", "echo mark<i>; sleep 5; echo ok > /tmp/ok; exec httpd -f -p 8080 -h /tmp"]` (the container serves `/ok` 5 s after it starts), `port=8080`, `health="/ok"`, `env = {"SEED": s, "STEP": i, "S": Secret(name), plus 0 to 2 random plain entries}`, `labels = {"step": i, "k": random token}`, `scale` a random choice of 1 and 2, `reserved_cpu` of 0.05 or 0.1, `reserved_memory` of 16Mi, 24Mi or 32Mi, `stop_timeout="1s"`. The five are pairwise different as JSON (checked by the harness), and every one differs from its predecessor in the command, the env and the labels, so each changes the pod template.
- The controller of every call is chosen by `Random(s)` among m1, m2, m4 (the leader and both followers, in any order). The reads after a call (history, status, pods, apps list) go through the controller of that call, because one client talks to one endpoint; the reads after the 5th call also go through each of the three. The seeds record the leader at the start and at the end of the seed.
- A pause of 0 to 300 ms (seeded) between calls.
- Bystanders deployed once before the seeds: app `c29-by` (`scale=0`), job `c29-byj` (manual). They and every other app of the cluster are compared before and after each seed.

## Definitions fixed before the run

- "The deployed document": the `spec` of the one resource in the body of the `POST /v3/deploy` the SDK sent (captured below the SDK), which must also equal `App.to_dict()` of the object that was passed.
- "Equal as JSON": equal after `json.loads` of both, compared as Python objects (key order does not matter, values and types do).
- "Consecutive": `rev[0] == r_before + 1`, `rev[i] == rev[i-1] + 1`, where `r_before` is `cluster.status().revision` read before the first call and every returned `Deployment.revision` is read from the object and from the raw answer (equal).
- "Gains exactly one entry per revision": after call `i` (1 to 5) `apps.history(app)` has exactly `i` entries and their ids, newest first, are `[rev[i-1], ..., rev[0]]`; each has `kind == "app"` and `resource_id == app id`.
- "created_at never increases from the newest to the oldest": for every pair of neighbours `h[k].created_at >= h[k+1].created_at`, at each read (after every call). The newest entry's `created_at` also lies within the call: from `t_start - 5 ms` to `t_end + 5 ms` of the wall clock around the call (a bound I add for "the leader's time").
- "Returns in under 5 s": monotonic time around `cluster.deploy(...)` is below 5.000 s for each of the 100 calls. `uptime` is recorded at the start and end of every seed.
- "Before its new pods are ready": in the same thread right after the call returned, `GET /v3/deployments/{id}` has a state other than `ready`, and no pod of `apps.pods(app)` with `generation == apps.status(app).generation` has `ready == true`. After the 5th call of every seed the app is waited ready (up to 120 s): the time from the return of the 5th call to the first poll that sees the app `ready` with `ready_pods == desired_pods` is at least 4.5 s (5 s sleep, minus the time between the container start and the return), so the order is not an accident of timing.
- "After each call the apps list holds the app with the declared values": `cluster.apps.list()` through the same controller contains the id once; the listed `App.to_dict()` equals the deployed document as JSON, and `env`, `labels`, `scale`, `reserved_cpu`, `reserved_memory` and `command` of it equal the declared values. After the 5th call the lists read through each of the three controllers are equal to each other and to the deployed document.
- "Secret references only": in every history entry `spec["env"]["S"] == {"secret": name}` and the marker value occurs in none of the history entries, of the 5 raw deploy answers and of the `changes` of the 5 receipts (searched as text, only the boolean is logged).
- "Resolved image digests": every history entry has a `resolved_images` map with an entry for the fixture image whose value ends with `@sha256:` and 64 hex digits; the 5 entries have the same map; the map's reference equals the one in the `resolved_images` of a preview (`dry_run=True`) of `D1` made before it is deployed (a preview commits nothing: the revision read after it equals the one before).
- "Other resources untouched": the `to_dict()` and `version` of every app of `apps.list()` except the seed's, and `apps.history` ids of each, the bystander job's `to_dict()`, `version` and `incarnation`, and the list of event ids of the cluster (all pages) are equal before and after the 5 calls, except that the event list gains events (it is compared only as: the old ids are all still there).
- A seed passes when all expectations of the seed hold; the run passes when all 20 seeds pass. The numbers of seeds, calls, histories and reads are recorded in `seeds.jsonl` (one row per seed with the seed, the controllers of every call and read, the leader, the revisions, the history ids and times, the durations and the loads).

## Negative control

Mutant `mut-COR-029`: `daemon/src/state/deploy.rs`, `commit()` bumps the cluster revision twice for a changed deploy (patch `double-bump.patch`, one added line), built from `2b0f1eaa` with `~/nca123/bin/mutant`. The same check, all 20 seeds, on a fresh cluster of the mutant. It must fail the sentence "5 returned revisions are consecutive integers / one above the previous" (`rev[0] == r_before + 1` and the steps), and must pass the checks the mutant does not touch (timing, spec equality, list values, secrets, bystanders). The record's other sentences would need other mutants; only this one was built.
