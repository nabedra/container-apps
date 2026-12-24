# COR-207 expectations (fixed before the counted run)

Record: "Batch deploy commits all apps in one revision". Product binary `~/nca123/rel/nca-f9505e7c`. Live cluster of 3 controllers
(m1, m2, m4) and a worker (m3), in place of the in-process cluster and the fake runtime (run-wide decision for records that name
an in-process cluster). Apps with no pod use `scale=0`. The record binds; an earlier reading of it (3 readers polling every 10 ms,
20 batches of 10, 5 orders on fresh clusters, an unrelated crash-looping app, a commit-one-by-one mutant) is the same as the record.

## Reading of the names (README table, and what no table covers)

- `cluster.deploy(a, b, c)` is `Cluster.deploy(App(...), ...)`; one `POST /v3/deploy` carrying every app, answered by a `Deployment`
  (`kind`, `action`, `revision`, `changes`). Table row: "`apps.deploy` ... is `cluster.deploy(...)`". `App(pod_spec=PodSpec(...))` is
  the flat `App(image=..., command=...)`. `cpu`, `memory` are `reserved_cpu`, `reserved_memory`.
- "the cluster revision": `cluster.status().revision`. `docs/api/v2.md` 10.3 (kept by v3.md): it counts declarative commits. A batch
  of changed apps "has one revision" (v3.md, "A changed batch has one revision. A no-op keeps its revision").
- "`Change` for every app that changed": `Deployment.changes`, one `Change` (`action`, `kind`, `resource_id`, `diff`,
  `requires_rollout`) per changed resource; a new app is `action == "create"`.
- "`unchanged`": `Deployment.action == "unchanged"` (the SDK literal; no change in `changes`, revision as before).
- "the leader's committed entry count for the deploy ... read from the harness": the in-process harness counter is a test-build hook
  (`fixture_committed_deploy_entries`, feature `integration-faults`) that the release binary does not have. It is read instead from the
  leader's Raft log, `/var/lib/nca/raft.db` table `log` on the leader's machine, read-only: the entries with `idx` greater than the
  highest `idx` before the call whose command type is `deploy_resources` or `deploy_apps` (JSON path
  `$.payload.Normal.command.type`), and the app ids inside it. Other entries (reports, allocations, housekeeping) are not deploys and are
  listed by type. No table covers this reading.
- "3 readers (one per controller) poll `apps.list()` every 10 ms": three threads, each with its own SDK client to one controller,
  `Cluster.apps.list()` (no filter), target period 10 ms between starts (a call that takes longer is followed at once by the next).
  The achieved period is reported. The batches' apps are removed (`apps.remove`) after each batch's window so that every list is one
  page (the daemon page is 100 apps; a list over several pages is not one snapshot, which would be a fault of the harness, not of the
  product). Observations while an app of a batch is being removed are not judged; only observations that start and end inside the window
  of the batch's deploy are (phase flag, below).
- "5 fresh clusters": 5 fresh live clusters, one after the other with the same prefix (`live clean`, `live prepare`, `live enroll`),
  each with its own CA and keys; the first one is also the cluster of parts 1, 3 and 4 (part 2 runs first on it, on a cluster that
  has no app).
- "`wait_ready` of the batch": `Deployment.wait_ready(timeout="60s")`. "within 60 s": from the answer of the deploy to the return.
- Left out for release 1.2.3: nothing. No sentence of the record is about `usage.query`, `usage.costs`, prices or price sheets.

## Parts and expectations

Seeds: part 1 `random.Random(207)` (entry controller of each batch, order of its apps, delay (30 to 60 ms) between the start of the batch window
and the call); part 2 orders `random.Random(2070 + k)` for k = 1..5 (a shuffle of the 10 ids, redrawn only if equal to the sorted order or
to an earlier order; entry controller `[m1, m2, m4, m1, m2][k-1]`); part 3 `random.Random(2073)`; part 4 `random.Random(2074)`.

### Part 1 (E1): 20 batches of 10 new apps, 3 readers

Batch n (n = 1..20): ids `c207-bNN-aM` (M = 0..9, never used before), image busybox of the fixture registry, `scale=0`, one label.
Per batch, before the call: revision R0 read at the leader; highest Raft idx X0 at the leader.

- E1.1 Every observation of every reader that starts and ends in the batch's window holds 0 or 10 apps of the batch (never 1 to 9), and
  no app of another batch (the 10 apps of part 2, present in the list on the first cluster, belong to no batch and are not judged).
  Judged on every observation of the window, all three readers.
- E1.2 The batch is answered `kind == "batch"`, `action == "created"`, `revision == R0 + 1`, `len(changes) == 10`, each change
  `action == "create"`, `kind == "app"`, the 10 ids exactly once.
- E1.3 The revision read at the leader after the answer is R0 + 1, and at each of the three controllers within 5 s of the answer: R0 + 1
  (per batch: advances by exactly one).
- E1.4 The leader's Raft log holds, after X0, exactly 1 entry of type `deploy_resources` or `deploy_apps`, and its app ids are the 10 ids of
  the batch.
- E1.5 Each reader sees all 10 apps within 5 s of the answer (the batch reaches every controller), and the transition from 0 to 10 is
  bracketed in each reader: the last observation with 0 apps and the first with 10 apps both lie in the window (bracket width reported).
- Reported, not judged: observations per reader, achieved period (median, p99, max), the number of observations whose request-response
  interval overlaps the deploy call's [start, answer], the entry controller and its role, uptime at the start and end.

### Part 2 (E2): the same batch, 5 argument orders, 5 fresh clusters

The batch: 10 apps `c207-o-aM` with differing `command`, `env`, `labels`, `reserved_cpu`, all with `scale=0`, declared in order k.

- E2.1 On each cluster: `kind == "batch"`, `action == "created"`, `revision == 1`, 10 changes of `action == "create"`.
- E2.2 The 5 orders are pairwise different.
- E2.3 The stored spec of each of the 10 apps (`App.to_dict()` and `version` of `apps.get(id)` at the leader, canonical JSON) is identical in
  the 5 clusters. The raw body of `GET /v3/apps/{id}` is compared as well and any differing member is named (reported).
- E2.4 The set of `Change` (`action`, `kind`, `resource_id`, `requires_rollout`, `diff`, canonical JSON, sorted) is identical in the 5
  clusters. Also reported: whether the list order of `changes` is identical, and `resource_id` and `id` of the `Deployment`.

### Part 3 (E3): repeated batch, and 1 changed with 9 unchanged

10 apps `c207-p3-aM`, `scale=0`, deployed once (new). Then the identical batch again, in another random order. Then the batch in a
third random order with one app (random index) changed (its `command` differs).

- E3.1 First deploy: `action == "created"`, revision R0 + 1, 10 changes.
- E3.2 Identical batch: `action == "unchanged"`, `revision` equal to the revision before (R0 + 1), `changes == []`, `kind == "batch"`;
  `status().revision` unchanged at the leader and at each controller; the `version` of each of the 10 apps and the length of each
  `apps.history` unchanged; no new event of type `app.*` in the event log after the first batch's last event.
  Reported (not judged, the sentence says "no revision"): the number of Raft entries of type `deploy_resources` after the call (the
  request is proposed and recorded with its idempotency key; no desired state changes).
- E3.3 1 changed and 9 unchanged: `action == "updated"`, `revision == R0 + 2`, `len(changes) == 1`, the change `action == "update"` and
  `resource_id` the changed app; `status().revision == R0 + 2`; the leader's log holds exactly 1 `deploy_resources` entry for it; the changed
  app's version is R0 + 2 and its history has 2 entries, the other 9 keep version R0 + 1 and 1 entry.

### Part 4 (E4): an unrelated crash-looping app

Baseline: a healthy batch of 10 (`c207-h0-aM`, `scale=1`, port none, `sleep 3600`) deployed and `wait_ready`, time reported as T0. Then the
unrelated app `c207-crash` (`scale=1`, command `sh -c "exit 1"`) is deployed alone and left until its pod counts at least 3 exits
(waiting at most 120 s; precondition). Then a second healthy batch of 10 (`c207-h1-aM`), `Deployment.wait_ready(timeout="60s")`.

- E4.1 Precondition (changed after a development run on a throwaway cluster, before any counted run: the daemon restarts the container
  inside one pod with a growing back-off and emits few `pod.failed` events, 2 in 120 s, so events cannot count the loop): before the second
  batch is deployed, `apps.status("c207-crash")` says `crash-looping` in its message and the pod's message counts at least 3 exits
  (`(N exits)`; waited for at most 120 s); at the end of the wait the message still says `crash-looping` with no fewer exits.
- E4.2 `wait_ready` of the second batch returns a status with `state == "ready"` within 60 s of the answer of its deploy, raises nothing.
- E4.3 The returned status lists exactly the 10 apps of the batch (not `c207-crash`), each `ready` with `ready_pods == 1`.
- Reported: T0 (baseline wait), T1 (second wait), `pod.failed` count of `c207-crash` before and after.

### Negative control (C1)

A debug build of `f9505e7c` plus `commit-one-by-one.patch` (the API node proposes one `deploy_resources` entry per app instead of one for the
batch; the answer is the receipt of the last app). The same part 1 on it. It must fail E1 in the way the record names: the revision
advances by 10 per batch (E1.3), the leader's log holds 10 deploy entries (E1.4), the answer lists 1 change (E1.2); readers may see 1 to 9
apps (E1.1). The control passes when E1.3 and E1.4 fail in all 20 batches.
