# COR-204 expectations (written before the first run, not edited after it)

Record: "Rollback redeploys the historical digest as a new revision" (`apps.rollback`, admin API v3). Product: daemon binary
`~/nca123/rel/nca-f9505e7c` (sha256 starts `bc55bdb1`), source commit `f9505e7c` (`git diff f9505e7c HEAD -- daemon sdk aws-handler` is
empty on this branch). Check: `check.py`, started by `run.sh`. Live fixture: prefix `nca-bl-cor204`, subnet `172.31.252`,
3 controllers (m1, m2, m4), 1 worker (m3), registry of the fixture at `172.31.252.29:5000`. Seed of the run: 204001.

## Reading of the record (README table, and what it lacks)

From the README table: `apps.rollback(app_id, revision)` is unchanged and returns a `Deployment`; `expected_revision` is `if_version`
(`If-Match`, compared with the app's own `version` from `GET /v3/apps/{id}`; COR-022, PYEDGE-005, EDGE-017); `apps.deploy` is
`cluster.deploy`; `refresh_images=True` is a field of the batch body; `apps.history`, `apps.restart`, `apps.stop`, `apps.start`,
`apps.status`, `apps.pods` are unchanged; "persistent volume" is not used.

What the tables do not cover, settled here:

1. "In-process cluster ... (fake runtime)" and "a 4 machines or in-process" reading: run on the live cluster of 3 controllers
   (INPROCESS decision). The local registry is the fixture registry; "pods on digest A" is read from `Pod.image` and from the
   running containers on the machines (image id equal to the config digest of A, `RepoDigests` contains `REPO@A`, `/marker`).
2. A "revision" of an app is an entry of `apps.history`; its id is the cluster revision of the commit. "r1", "r2" are the ids of the
   first and second entries. "A revision above the newest" is newest id + 1. "A revision of another app" is an id of the history of
   another app (`c204-other`).
3. `Revision` has no `to_dict()`. "r3's `to_dict()` equals r1's" is read as: `kind`, `resource_id`, `spec` and `resolved_images` of
   the new history entry equal those of r1 (the id and `created_at` are the commit's own), and `GET /v3/apps/{id}` without `version`
   equals the same read taken when r1 was current.
4. "Byte-identical" history entries: the raw text of each item of the `GET /v3/apps/{id}/history` answer (cut out of the body by
   a JSON decoder) is compared as bytes, before and after.
5. "State dump identical": for each of the 3 controllers, the API snapshot (raw `GET /v3/apps/{id}` sha256 and version, raw history
   sha256 and ids, `GET /v3/cluster/status` revision, count and highest id of `/v3/events`, the app's pods without volatile fields)
   and the stored state read with `sqlite3 -readonly /var/lib/nca/state.db` (state_meta counters, all of `app_decl`, `revision_v2`,
   the declarative `resource` rows, count and highest seq of `deployment` and `event`), equal before and after, and equal across the
   three controllers.
6. "Generation numbered above every generation the app has had": the maximum of every generation seen before the call: `generation`
   of `apps.status` and of every pod in samples taken every 0.5 s since the app was first deployed, and the label `nca.generation` of
   every container event of the 4 machines' Docker. The new generation is `apps.status().generation` after the call, and must equal
   the generation of all new pods.
7. "Surge-then-retire": read from the Docker events of the 4 machines and the samples: at most one more running container than the
   desired count at any time, never fewer than the desired count, each old container stops only after a container of the new
   generation started, and `apps.pods` shows at least the desired number of ready pods in every sample. A sample gap above 1 s is
   reported with the load average.
8. "An autoscaled app": `Autoscale(min, max, rules=[Metric.custom("q", target=100, source="external", max_age="1h")], cooldowns "1s")`,
   driven by `apps.metrics_push` (desired = ceil(total / 100), within min and max). "The count" is `apps.status().desired_pods`
   and the number of pods. A rollback that changes only the bounds changes no container, so no new generation is expected there;
   the generation before and after is reported, not judged.
9. Nothing in this record is about `usage.query`, `usage.costs`, prices or price sheets: nothing is left out for 1.2.3.

## Setup

- `c204-pin`: busybox + one layer, scale 3, tag `live/pin-c204:stable`, pushed as image A (marker `A`), later image B (marker `B`) under
  the same tag. `c204-web`: tags `live/web-c204:v1` (marker `v1`) and `:v2` (marker `v2`), `env MODE`, scale 4. `c204-other`: scale 2,
  busybox. `c204-auto`: autoscaled. All with a command that exits at once on SIGTERM, `reserved_cpu` 0.05, `reserved_memory` 16Mi.
- Samplers (every 0.5 s, through the three controllers in turn) and the Docker event streams of the 4 machines run from the first
  deploy to the end. Each write goes through the controller drawn by the seed.

## Part A: tag moved (the record's "in-process" part)

- A1. Deploy A (r1): `created`, 3 pods ready on A. B pushed under the same tag; `refresh_images=True` deploy: `updated`, revision r2, 3 pods on B.
  The registry's tag answers B at the rollback.
- A2. `apps.rollback(pin, r1)` returns revision R+1 where R is the cluster revision read before; `status().revision` is R+1; the history
  has one more entry (new newest id R+1) and the list of older ids is unchanged. The new entry equals r1 as in reading 3;
  `resolved_images` of the new entry is `{REPO:stable: REPO@A}`. Within 120 s all 3 pods have `Pod.image == REPO@A`, are ready, have the
  generation of `apps.status`, which is above every earlier one, and exactly 3 containers run, each with image id = config digest of A,
  `RepoDigests` containing `REPO@A` and marker `A`, although the tag now serves B (registry HEAD).
- A3. The raw texts of the entries r1 and r2 are byte-identical before and after the rollback (and at the end of the run).
- A4. Three refusals, each through each of the 3 controllers (leader and both followers; 9 calls, in the order the seed gives):
  revision of another app (`not_found` or `invalid`: `NotFoundError` / `ValidationError`), revision newest + 1 (same), and
  `if_version` = the app's version - 1 with a valid revision (`ConflictError`, `conflict`). After every call the state dump of reading 5 is
  equal to the one before on every controller and across controllers, and the machines' Docker holds 0 container events of the app in
  the window of the 9 calls.
- A5. `apps.stop(pin)`; once stopped (0 pods), `apps.rollback(pin, r2)` commits a new revision (R+1); the app stays stopped
  (`status.stopped`, 0 pods in every poll of the 40 s after, 0 `create` or `start` container events of the app); `apps.start(pin)` then runs
  the declaration of r2: 3 pods ready on B, generation above every earlier one.

## Part B: tags not moved

- B1. `c204-web` r1 (v1, `MODE=one`, scale 4) ready; r2 (v2, `MODE=two`) ready; `apps.restart`: `action` restarted, generation +1, ready.
- B2. `apps.rollback(web, r1)`: within 180 s exactly 4 pods ready (apps.pods), all at one generation above every earlier one,
  each `Pod.image` equal to `resolved_images` of r1, and 4 running containers (no others) each with the v1 image (config digest, `RepoDigests`,
  marker `v1`) and `MODE=one`. Cluster revision +1, one more history entry, spec and `resolved_images` equal to r1's, `GET /v3/apps/web`
  (without version) equal to the read taken at r1. Surge-then-retire (reading 7).
- B3. Then `apps.rollback(web, r2)` and again `apps.rollback(web, r1)`: each within 180 s, the same checks against r2 (v2, `MODE=two`) and r1,
  each at a generation above all earlier ones, each revision +1.
- B4. `c204-other`: the container ids (`docker ps -a` on the 4 machines), its pods' generations and its history are the same before the
  first rollback and after the last; 0 container events of it in the window.
- B5. `apps.stop(web)`; once stopped, `apps.rollback(web, r2)`: new revision; the app stays stopped: 0 pods in every poll of 40 s, 0 `create` or
  `start` container events of web; `apps.start(web)`: 4 pods ready within 180 s on the declaration of r2 (v2, `MODE=two`), generation above all earlier ones.
- B6. `c204-auto` (bounds 1 to 4 at its first revision a1, count raised to 3 by `metrics_push q=300`; a2 with bounds 1 to 2: the count is 2):
  `apps.rollback(auto, a1)`: in every sample after the call returns the count is within 1 to 4 and at least 2 (kept, not reset to the minimum);
  then `apps.rollback(auto, a2)` with the count at 3 (after the autoscaler took it back up, if it does within 120 s; if it does not, the
  case is reported as not observed): in every sample after the call returns the count is within 1 to 2, and the final count is 2.
- B7. The history entries before the first rollback are byte-identical at the end of the run for web, pin, other and auto.

## Controls

- Control 1 (`rollback-resolves-again.patch`, binary `mut-COR-204`): a rollback without `If-Match` is turned into a deploy of the old
  declaration with `refresh_images`, which resolves the tag again. The same `check.py` runs on it; expected to fail A2 (resolved_images, Pod.image and
  containers B instead of A, entry not equal to r1). B-part checks may pass (tags are not moved there).
- Control 2 (`rollback-reuses-generation.patch`, binary `mut-COR-204-gen`): the rollout of a rollback takes the generation number the
  target revision's own deployment had. Expected to fail the generation checks (A2, B2, B3, A5, B5: generation above all earlier ones).
- The same `check.py` and the same expectations on each; nothing is changed for a control.

## What a run prints

One line `ok`/`FAIL` with tag and numbers for every expectation, `info` lines for what is reported only, the seed, `uptime` at the start
and the end, and the timing of every rollback beside the load average.
