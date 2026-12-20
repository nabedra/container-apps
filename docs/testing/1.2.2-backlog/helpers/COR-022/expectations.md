# COR-022 expectations (written before the first run)

Record: "expected_revision guards each write". Product: daemon binary `nca-2b0f1eaa` (sha256 starts `98e439d5`), Python SDK of
branch `bl/COR-022` (identical to `2b0f1eaa`). Check: `check.py`; control: `scale-only-no-revision.patch`; both started by `run.sh`.

## What the record asks for, and what this run does with it

- "Simulated cluster of 3 nodes, 20 seeds, one client, calls in sequence": the live cluster of 3 controllers (m1, m2, m4; m3 is
  a worker) replaces the simulation. 20 seeds, 1 to 20. Each seed is one client doing calls in sequence (no concurrency), so
  the seeds also run one after the other: the cluster revision is global, and two seeds in parallel would move it under each
  other. The seed drives, with `random.Random(seed)`: the controller each of the 4 trials of the seed talks to (m1, m2 or
  m4), the order of the 4 trials, the target scale of the scale-only deploy (1 or 2), the values of the changed environment
  variable, and which read-only calls (3 to 6 of 8) are made.
- The earlier reading of the task ("3 nodes in sim, one client in sequence; a revision-counter mutant that ignores scale-only
  deploys; 20 seeds") matches the record text. Nothing else of it is used.
- `ClusterStatus.revision`: `cluster.status().revision`, read through the controller of the trial. Unchanged by the 1.2 table.

## Reading of `expected_revision` (the README table maps it; the mapping below is mine where the table has no row)

The table maps `expected_revision` to `if_version` (`If-Match`). On 1.2.2 (API v3):

- `apps.remove(id, if_version=v)` and `apps.rollback(id, revision, if_version=v)` take the `version` of the app as read by
  `apps.get(id).version`. A different version is `409 conflict` and nothing is written (`daemon/src/state/deploy.rs`
  `check_version`, which compares with `app_decl.revision`). The version is the app's own, not the cluster revision. In a
  sequence on one app that no other write touches, the two are the same number; the check prints both everywhere.
- A direct deploy carries no precondition (`deploy.rs` header "A deploy carries no precondition"; plans/1.2.0/cluster.md "Drop
  global `expected_revision`"; PYCOR-038 and IDM-201 rows of the README). The stale deploy of the record is therefore read as in
  those two records: `p = cluster.deploy(declaration, dry_run=True)` (a reviewed preview), another write changes the app, then
  `cluster.deploy(p)` is refused with `ConflictError` when a reviewed input changed (`state/batch.rs`, `dependencies`, `stale`).
  "A call carrying `expected_revision` equal to the current revision" is the preview taken after the last change of the app.
- `cluster.deploy(a, b, expected_revision=stale)` is one preview of the batch `[a2, b2]` taken before a scale-only change of
  one of the two, committed after it.
- "returns the new revision": a deploy and a rollback return a `Deployment` whose `.revision` is the cluster revision after
  the commit. `apps.remove` returns the list of changes (empty here), so the new revision of a removal is read from the raw
  answer of the `DELETE` (`{"removed": true, "revision": n}`, seen on a probe run) and from `status().revision`.
- Not covered by any table: the record's sentence says the value passed is the cluster revision. On 1.2.2 the value for remove
  and rollback is the app's version, and the preview has no number at all. After another app is changed, the cluster revision
  is no longer the version of the app, and a call carrying the cluster revision is refused although it was "equal to the
  current revision" (part X3 shows this; it is reported, not judged).
- Sentences of the record about prices, `usage.query` or costs: none in this record.
- "The declaration of p is unchanged byte for byte": the body bytes of `GET /v3/apps/<id>` (raw HTTPS, same controller, sha256)
  before and after the refused call, and the stored declaration rows of the three controllers (see "State").
- "The generation of p does not move": `apps.status(id).generation`, the rollout counter of the app.

## State read before and after every refused call

- API: `status().revision`; raw `GET /v3/apps/<id>` body bytes; `apps.status(id).generation`; ids of `apps.history(id)`; sorted
  pod ids of `apps.pods(id)`.
- Stored state of each of the 3 controllers, read with `sqlite3 -readonly /var/lib/nca/state.db` inside the machine: the rows
  of `state_meta` with the keys `cluster_revision`, `deployment_seq` and `incarnation_seq`; the rows of `app_decl` and of
  `revision_v2` of the ids of the trial; the rows of `resource` of kind `app`, `route` and `volume` of those ids. No secret is
  in these tables for these apps. (`event_seq`, `resource_version` and pod rows are left out: pod events move them while
  a rollout runs, which was seen on a probe.) Before a "before" dump, the three controllers are polled until their
  `cluster_revision` equals the expected one (at most 10 s, the wait is printed). "Unchanged" means the text of the dump of a
  controller after the call is equal to the dump of the same controller before it.

## Trials (4 per seed; each has its own app ids `c22-<tag>-<seed>-<trial>...`, scale 0 at creation, busybox of the fixture
registry that exits at once on SIGTERM, 0.05 core, 16 MiB, no port; environment variable `V` is the changed field)

Notation: r(x) = `status().revision` after step x. A "judged line" is one line `ok`/`FAIL` of the log.

**D (deploy guard, then remove guard): one app `x`.**

- D1 `deploy(x)` creates it: `Deployment.action == "created"` and `.revision == r0 + 1`, `status().revision` the same.
- D2 3 to 6 read-only calls (`apps.list`, `apps.get(x)`, `apps.status(x)`, `apps.history(x)`, `apps.pods(x)`, `status()`,
  `cluster.resources()`, `jobs.list()`; the seed picks) each followed by `status()`: all give `r1 = r(D1)`.
- D3 the identical deploy: `action == "unchanged"`, `.revision == r1`, `status().revision == r1`, `apps.get(x).version` as before.
- D4 `P_stale = deploy(x with V=v1, dry_run=True)`, then `status().revision == r1` (a preview writes nothing).
- D5 `deploy(x with scale s)` (scale-only, s from the seed): `.revision == r1 + 1`, so `r2 != r1`; `status().revision == r2`;
  `apps.status(x).generation` equal to the one before (g1). Printed, not judged: `apps.get(x).version` (`v2`).
- D6 `deploy(P_stale)` raises exactly `ConflictError`; then the unchanged-state lines of the section above all hold: revision `r2`,
  body bytes, generation, history ids, pod ids, stored state of 3 controllers (7 judged lines: the class, then 6 unchanged-state lines).
- D7 `P_ok = deploy(x with V=v1, scale s, dry_run=True)` (preview at r2: `status().revision == r2` after it); `deploy(P_ok)`
  returns a `Deployment` with `.revision == r2 + 1 =: r3`; `status().revision == r3`; `apps.get(x)` declares `V == v1` and
  `scale == s`; `apps.status(x).generation == g1 + 1` (the environment changed, so the rollout counter moves).
- D8 `apps.remove(x, if_version=v2)` (the version read after D5) raises exactly `ConflictError`; the unchanged-state lines hold
  (7 judged lines: the class, then 6 unchanged-state lines).
- D9 `apps.remove(x, if_version=v3)` with `v3 = apps.get(x).version` read after D7: returns; `status().revision == r3 + 1`; the
  raw `DELETE` answer has `revision == r3 + 1` and `removed == true`; `apps.get(x)` raises exactly `NotFoundError`.
- D10 `status().revision` read on each of the 3 controllers equals `r3 + 1` within 5 s (the lag is printed).

**B (rollback guard): one app `y`.**

- B1 `deploy(y)` creates it (as D1); `r1 = status().revision`, `v1 = apps.get(y).version`. `deploy(y with scale s)` (scale-only):
  `.revision == r1 + 1 =: r2`, `r2 != r1`, generation unchanged.
- B2 `apps.rollback(y, r1, if_version=v1)` (v1 stale since the scale-only change) raises exactly `ConflictError`; the
  unchanged-state lines hold (7).
- B3 `apps.rollback(y, r1, if_version=v2)` with `v2` read after B1: returns a `Deployment` with `.revision == r2 + 1 =: r3`,
  `status().revision == r3`, `apps.get(y).scale == 0` (the declaration of revision `r1`), `len(apps.history(y))` grew by 1.
- B4 `apps.rollback(y, r2, if_version=v2)` (stale now) raises exactly `ConflictError`; the unchanged-state lines hold (7).
- B5 `apps.rollback(y, r2, if_version=v3)` with `v3` read after B3: `.revision == r3 + 1`, `status().revision` the same,
  `apps.get(y).scale == s`.
- B6 as D10 for `r3 + 1`.

**W (batch guard): two apps `a` and `b`, deployed in one call.**

- W1 `deploy(a, b)`: `action == "created"`, `.revision == r0 + 1` (one revision for the batch).
- W2 `P_stale = deploy(a2, b2, dry_run=True)` (both with a new `V`), `status().revision == r1` after it. Then the scale-only
  deploy of one of the two (the seed picks which): `.revision == r1 + 1 =: r2`.
- W3 `deploy(P_stale)` raises exactly `ConflictError`; unchanged-state lines for both apps hold (7 lines, the body line over `a` and `b`).
- W4 `P_ok = deploy(a2, b2, dry_run=True)` at `r2`; `deploy(P_ok)` returns `.revision == r2 + 1 =: r3`, `status().revision == r3`
  (one revision for two apps); `apps.get` of both declares the new `V`.
- W5 as D10 for `r3`.

**U (no precondition is unconditional): one app `z`.**

- U1 `deploy(z)` creates it; `v_old = apps.get(z).version`; `deploy(z with scale s)` (no preview, no condition): `.revision == r1 + 1`.
- U2 `apps.rollback(z, r1)` without `if_version`, although `v_old` is stale: `.revision == r2 + 1`, `status().revision` the same.
- U3 `apps.remove(z)` without `if_version`: `status().revision == r3 + 1`, raw answer `revision == r3 + 1`, `apps.get(z)` raises
  `NotFoundError`.

Every judged line must hold in every seed. The apps of a trial that are still there at its end are removed afterwards without
a condition (not judged).

## Parts outside the seeds (once, after seed 20; each is printed with its answer; not counted in the verdict lines)

- X1: `deploy(app, expected_revision=1)`, `apps.remove(id, expected_revision=1)` and `apps.rollback(id, 1, expected_revision=1)`
  raise `TypeError` before any request (the SDK of 1.2.2 has no such argument).
- X2: a raw `POST /v3/deploy` of a changed app with `If-Match: <stale number>`: the header is ignored and the deploy commits
  (`revision + 1`), as in "A deploy carries no precondition".
- X3: apps `u` and `w`; `v_u = apps.get(u).version`; `deploy(w changed)` moves the cluster revision to `R > v_u`;
  `apps.remove(u, if_version=R)` raises `ConflictError`; `apps.remove(u, if_version=v_u)` succeeds.

## Negative control

`scale-only-no-revision.patch` (against `2b0f1eaa`, `daemon/src/state/deploy.rs`, function `commit`): a deploy whose only change
to an app is its `scale` neither bumps `cluster_revision` nor changes the app's stored revision (`app_decl.revision`) and writes
no `revision_v2` row; the new scale is still stored and applied. The same `check.py` runs on the cluster built with that binary
(20 seeds, same expectations). Expected failures: D5/B1/U1/W2 (`.revision == r1 + 1`, `r2 != r1`), D6 and W3 (the stale
preview commits instead of raising `ConflictError`), D8-like lines where a version read after the scale equals the one before.
The control must fail in D6 and W3 with "no exception".

## Harness rules fixed before the counted run

- Before the "before" snapshot of every refused call the check waits until every pod of the apps is ready and the pod ids are
  the same on 3 polls 0.7 s apart (at most 60 s; the wait is printed as `settle`, a timeout is printed as `WARN` and counted at
  the end; it is not a judged line). This keeps a rollout that is still running from being mistaken for a change made by the
  refused call.
- The leader of the cluster is read at the start of every seed and written into the seed's header line; the controller of every
  trial is named in the `plan` line. The raw log of every judged line (with the seed and the load average) is `steps.jsonl`.
- A script test on a throwaway seed (99, ids tagged `p22`) was run once before the counted run: 68 judged lines, 0 failed; its log
  is not kept as evidence.
- Seeds run one after the other: 20 seeds, 4 trials each, about 70 s a seed at the load of this laptop (about 25 minutes).
