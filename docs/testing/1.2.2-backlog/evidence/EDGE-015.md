# EDGE-015 Empty collections equal omitted ones

First attempt. Facts as observed, sentence by sentence. The expectations were written before the first run (`helpers/EDGE-015/expectations.md`) and were not changed afterwards.

## What was run

| | |
|---|---|
| Branch, tree | `bl/EDGE-015`, product source `2d68f36e` (`git diff 2d68f36e -- daemon sdk aws-handler` empty after every run; each `env.txt` ends with an empty `git status`). |
| Product | `~/nca123/rel/nca-2d68f36e`, `nca 1.2.2`, release build, sha256 `a7b7366b6a3b7314a9e78794d03f87f3df5cfaabcf2364b5fa4d8259e09d3d5c`, used by path. SDK under test: `sdk/python/src` of the tree, sha256 of its `.py` files `745d902136c44edb4b90a570f049f815711bd7e7689ec17c996275b3100fb217`. |
| Control binary | `~/nca123/rel/mut-EDGE-015`, a debug build of `2d68f36e` plus `helpers/EDGE-015/empty-differs-from-omitted.patch`, sha256 `2e813647c078db499b14592969681b181dbdd9a9d9e688cd043d7e6d2d1c66de`. |
| Topology | Multi: the Docker fixture (`~/nca123/bin/live prepare`, `enroll`): controllers `m1` (leader in every run), `m2`, `m4`, worker `m3`, each a systemd container with its own Docker 26.1.5, host Docker 29.1.3, Python 3.14.4, registry container as fixture. Single: one fresh machine `m1` made by `helpers/shared/fleet.sh` (`FLEET_SIZE=1`) and `nca init`; `voter_ids` has 1 entry, `machines` 1, `revision` 0, `app_count` 0 before the first deploy (C0). |
| Why the cluster is live | The record names a "simulated cluster, 3 voters" with fake runtime counters. The old in-process harness does not run on 1.2, so the part runs on the live cluster of 3 controllers; the runtime counters are Docker's event stream on all four machines (`docker events --since/--until`, lifecycle actions `create start die kill stop destroy restart pause unpause oom`). The record names no seed and no count; the only random choice is which controller gets which call in A3, A4, A5 and B, from `random.Random(20261215)` (seed written in each `results.json`); A1 and A2 use fixed controller pairs (leader to follower 1, follower 1 to follower 2, follower 2 to leader). |
| Cluster time | Multi product 347 s of check, multi control 122 s, single product 59 s, single control 56 s, plus about 1 to 2 minutes of bring-up each: well under the 60 minutes of the brief. No part was cut. |
| Reruns | None. Every run was run once. |

How a run is made, from the clone root (exact commands in "Rerun" below). The documents are sent as raw JSON through the SDK's transport (`Transport.request("POST", "/v3/deploy", {"resources": [...]})`), so a member that is left out is absent from the body and a member given empty is `[]` or `{}` on the wire. The SDK's own objects cannot make that difference: `App.to_dict()` writes every collection (observed in A4: `{"routes": [], "connects_to": [], "volumes": {}, "labels": {}, "env": {}, "files": {}, "requires": {}}` for the omitted form).

## Reading of the record (set down before the run)

| The record says | Read as |
|---|---|
| `apps.deploy`, `Deployment.action`, `apps.get()` | `POST /v3/deploy` with one `app` resource, the `action` of the answer (also parsed with the SDK's `Deployment`); `GET /v3/apps/{id}` |
| `PodSpec.env={}` | flat `env: {}` (table row `App(pod_spec=PodSpec(...))`) |
| `nca app deploy -f` | `nca deploy -f FILE`, the file `{"resources":[{"kind":"app","spec":{...}}]}` (table and v3.md "Command line") |
| "every collection" | the seven list or map members of the 1.2.2 app that may be empty: `routes`, `volumes`, `labels`, `env`, `files`, `requires`, `connects_to` |
| `handlers=[]` | **no table covers it.** An app has no `handlers` member on 1.2.2; the row `Handler(event, ...)` in an app maps it to `Job(on=[...])`, which is not a field of an app. Observed in A5 and not judged as a sentence of the record. |
| "revision unchanged", "no new revision" | answer `revision` equal to the first deploy's and to the cluster revision before and after; `apps.get` `version` and `history` length do not move |

Definitions of "equal" fixed before the run: `expectations.md`, section "Definitions". In short: documents equal after dropping `id`, `version` and the domain of a route; "same pods removed or kept" is the count of containers of the app that kept, lost or gained a Docker container id plus pod count and generation; "same events" is the multiset of event types of the app after a cursor, and `app.updated` with the same `requires_rollout` and generation; stored state is `app_decl` of each controller's `state.db` read with `sqlite3 -readonly`.

Not applicable to this record: nothing in it concerns `usage.query`, `usage.costs`, prices or price sheets, so no sentence was left out for release 1.2.3.

## Observations, sentence by sentence

Labels in the logs: `A1.n.k` is run n of A1 and its step k (1 first deploy, 2 second deploy); `B<n>.k` is pair n and the measure k of part B (k as in `expectations.md`, B1 to B8); `C1`, `C3`, `C4`, `C5` are the single-VM apps `e15-c1` to `e15-c4`, with `.1` the first deploy, `.2` the second and `.3` the readings after it. Raw: `assets/EDGE-015/multi-product/check.log` and `results.json`, `single-product/...`.

**Specification: "a collection field given as empty means exactly the same as the field left out ... the normalized declarations are equal ... deploying one after the other is a no-op (`unchanged`, no new revision, no rollout, every pod keeps its container id)".** Observed true for `routes`, `volumes`, `labels`, `env` (and `files`, `requires`, `connects_to`), in both orders.
* A1, 3 runs of an app of 2 pods (`e15-a1-1` to `-3`), controller pairs m1 to m2, m2 to m4, m4 to m1 (leader m1): the document without the 7 collections answers `created` (revisions 1, 2, 3); the same document with all 7 given empty answers `unchanged`, 0 changes, revision 1, 2, 3 (equal to the first answer), cluster revision 1, 2, 3 before and after, SDK `Deployment` read from the answer `unchanged`. Six seconds after, `apps.get` (version 1, 2, 3), history (1 entry), pods (2, ids and generations), the whole event list (16, 24, 32 events) and the 2 containers (id, start time, restart count) are as before; 0 Docker lifecycle events on the 4 machines in the window (0 of the app); registry manifest/blob requests 26, 28, 30 before and after.
* A2, 3 runs (`e15-a2-1` to `-3`), reverse order: all 7 empty first (`created`, revisions 4, 5, 6), then the omitted document and then the empties again: 6 of 6 answers `unchanged` with the same revision, and the same readings as A1 (0 Docker events, equal containers, events, history, `apps.get`). Answer times: A1 884.2, 47.9 and 48.0 ms (the first call of a client includes its TLS setup), A2 15.5 to 131.6 ms; load 10.6 at the start of part A.
* A3, one collection at a time on 7 apps of scale 0: each of `routes`, `connects_to`, `volumes`, `labels`, `env`, `files`, `requires` given empty after the app that leaves it out: `created` then `unchanged`, revision 7 to 13 each time equal in both answers and in the cluster, history 1, 0 new events.
* A4: `App.from_dict` of both documents compare equal, have equal `to_dict()` and equal hash; `App(...)` equals `App(..., routes=[], volumes={}, labels={}, env={}, files={}, requires={}, connects_to=[])`; `cluster.deploy(first)` `created` (revision 14), `cluster.deploy(second)` `unchanged` (revision 14), 0 changes. Over the SDK the two forms are one wire document, so A4 shows equality of the SDK objects, not of the daemon's reading of absent versus empty (A1 to A3 do).
* "A scalar such as `scale=0` is outside this record": A3 uses `scale=0` only to avoid pods; no scalar is compared.

**Specification: "an empty collection never removes or keeps more than an omitted one", and PASS: "an app that has 1 route, 1 volume and labels, ... `routes=[]`, `volumes={}`, `labels={}` on one copy and the same fields omitted on a second identical copy: `apps.get()` is equal on both, the same pods are removed or kept and the same events are committed".** Observed true in 2 pairs (scale 2, 1 route, 1 `local` volume of 64Mi with `retain` true in pair 1 and false in pair 2, 2 labels; pair 1 gives the empties first, pair 2 the omitted form first; load 11.3 at the start of part B).
* Before: the two copies equal in each pair (B1.1); 2 pods ready each.
* Redeploy answers: `updated` on all 4, change triples (action, kind, requires_rollout) equal: remove route false, remove volume true, update app true. Revisions 18 and 19 in pair 1, 22 and 23 in pair 2 (one new revision per redeploy).
* After: `apps.get` equal on both copies in both pairs (routes `[]`, volumes `{}`, labels `{}`; `version` differs, as the commits are two); history 2 entries each, specs equal after `id`.
* Pods: containers kept, removed, new: (0, 2, 2) on both copies of both pairs (the volume change needs a rollout, so every pod was replaced on both); pod counts 2 and 2, generations `[1, 1]` before, `[2, 2]` after on all four apps.
* Docker lifecycle events per app, equal on both copies of both pairs: `create 2, destroy 2, die 2, kill 4, start 2, stop 2`.
* Volumes: pair 1 `(data, slot 0, retained, local)` and `(data, slot 1, retained, local)` on both copies; pair 2 none on both.
* Events after the redeploys: both copies `app.updated 1, pod.scheduled 2, pod.started 2, pod.ready 2, pod.draining 2, pod.stopped 2`; `app.updated` `(requires_rollout, generation)` = `(true, 2)` on both.
* Stored state: `app_decl` rows of both copies are identical across the three controllers (declared, `normalized_hash`, revision) and the declared documents of the two copies are equal after `id` (pairs 1 and 2).
* "the same pods are removed or kept" is measured here only in the case where the redeploy removes the route and the volume and so replaces every pod; it was not measured where an empty collection leaves the container view unchanged (there A1 and A2 show every container kept).

**PASS: "Simulated cluster, 3 voters: deploy an app that leaves every collection out, then the same app with every collection given empty: the second `apps.deploy` answers `unchanged` and the revision is unchanged."** Observed true on the live cluster with 3 voters (`voter_ids` 3), 3 of 3 runs, each through two different controllers: see A1 above.

**PASS: "Live cluster of 1 VM: `nca app deploy -f` of a document with `"routes": []` on a fresh cluster exits 0 and the same document with the field removed is `unchanged`."** Observed true (single product run, load 8.9 at the start):
* C1: `nca --json deploy -f` of the document with `"routes": []` (no other collection) on the fresh cluster: exit 0, `created`, revision 1, 130.7 ms. The same document with the member removed: exit 0, `unchanged`, 0 changes, revision 1, 101.7 ms; cluster revision 1 before and after; the pod's container `a5aa00fb6840` before and after with the same start time; 0 Docker lifecycle events.
* C3 (reverse, `e15-c2`): without the member first (`created`, revision 2), with `"routes": []` second: exit 0, `unchanged`, revision 2, 58.0 ms; same container, 0 events.
* C4 (text output, `e15-c3`): second deploy exit 0, stdout `batch app/e15-c3: unchanged (revision 3, deployment d-6)`.
* C5 (`e15-c4`): all 7 collections empty after the document that leaves them out: exit 0, `unchanged`, revision 4.
* Each of the four apps was ready (1 pod) and waited 5 s more before its second deploy.

**PASS: "Negative control: a build that reads an empty list as different from an omitted one commits a new revision and fails."** Observed: the control fails the same checks the product passes (below).

**PASS: "Evidence: commit hash, the exact commands, and the local run log."** Commit hash, commands and logs are in this note and under `assets/EDGE-015/`.

## Negative control

`helpers/EDGE-015/empty-differs-from-omitted.patch` changes two places. In `daemon/src/api/v2/batch.rs`, `workload()`, the API node flips a byte of the declaration's `hash` when the raw app document has any of the seven collections given as an empty array or object. In `daemon/src/state/deploy.rs`, `deploy_apps()`, line 798, the state machine flips the same byte of the effective hash when `d.normalized_hash` is not the SHA-256 of the canonical `declared`; so the no-op comparison (`changed()`, line 705) reads an empty collection as a different declaration from an omitted one, while the stored `declared` document stays equal. All three controllers run the mutant.

* Multi control (`assets/EDGE-015/multi-control/check.log`, load 6.3 at the start): 77 expectations, 34 failed. A1 fails in 3 of 3 runs: the empties after the omitted document answer `updated` (0 changes) with revision 2, 4, 6 where the first answer had 1, 3, 5; cluster revision before 1 and after 2 (3 to 4, 5 to 6); history 2 entries, one new event in the event list, `apps.get` version 2 instead of 1. A2 fails in 3 of 3 runs, 6 of 6 second and third deploys `updated` (e.g. `e15-a2-1` revisions 7, 8, 9). A3 fails for all 7 collections (`created` then `updated`, revision n then n+1, history 2, 1 new event). Part B was not run on the mutant: it leaves the stored `declared` equal, so B cannot tell it apart (planned in `expectations.md`).
* Single control (`single-control/check.log`, load 5.3): 17 expectations, 8 failed: C1.2, C3.2, C4.2, C5.2 answer `updated` (revisions 2, 4, 6, 8; text `batch app/e15-c3: updated (revision 6, ...)`), and C1.3, C3.3, C4.3, C5.3 see the cluster revision move (1 to 2, 3 to 4, 5 to 6, 7 to 8). Exit codes stay 0. The pod's container and the Docker events did not change (0 events): the mutant commits a revision and does not roll out.
* A4 passes on the mutant (`cluster.deploy(first)` `created` revision 30, `cluster.deploy(second)` `unchanged` revision 30), because the SDK writes the seven collections in both calls. `expectations.md` lists A4 among the checks the control is expected to fail; that sentence of the plan was wrong, and it was not edited. The records' own checks (A1, A2, A3, C) do fail.
* The control binary is a debug build; the product binary is the release build.

## Not covered or not observed

* `handlers=[]`: not testable on 1.2.2 (table gap above). Observed in A5: an app with `"handlers": []` is refused `invalid` (`resources[0].handlers: unknown field`, preview).
* The mapped job field: a manual job `{...}` followed by the same job with `"on": []` is refused `invalid` (`resources[0].on: provide one or more event patterns`), while a job with `on` left out is a manual job. A job with `env`, `labels`, `files`, `requires` and `connects_to` given empty after one that leaves them out answers `unchanged`, same revision (15). The record speaks of an app declaration, so these two are observations, not judgements.
* `command: []` (a list) is refused `invalid` (`must not be empty; use null to keep the image's entrypoint`, preview), as v2.md section 7.1 says "non-empty list ... when given"; it is not an empty collection of the record.
* The fake runtime counters of the simulated cluster are Docker's event counts on the machines; no in-process harness ran.
* Each pair of B ran once with 2 pods per copy; the path where an empty collection changes nothing in the container view is shown by A1 and A2, not by B.
* One run of each part; no seeds beyond the controller choice; the record names none.
* The control is one mutant, a hash marker, and was run on parts A and C only.

## Product observations

None that contradict the record on 1.2.2. Beside it:

* `daemon/src/v3.rs` line 198 refuses the member `handlers` of an app even when it is `[]`; the answer comes through `first_workload_error` in `daemon/src/api/v2/batch.rs`.
* `daemon/src/v3.rs` lines 266 and 272: a job with `"on": []` is refused, a job without `on` is a manual job. For the field that replaced app handlers, empty is not the same as omitted.

## Rerun

On a clone at `2d68f36e` with the WSL fixture, from the repository root:

    export LIVE_PREFIX=nca-bl-edge015 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t6
    H=docs/testing/1.2.2-backlog/helpers/EDGE-015
    A=docs/testing/1.2.2-backlog/evidence/assets/EDGE-015
    bash $H/run.sh multi product  $A/multi-product     # parts A, A5, B on 3 controllers and a worker
    bash $H/run.sh single product $A/single-product    # part C on one fresh machine
    ~/nca123/bin/mutant $H/empty-differs-from-omitted.patch ~/nca123/rel/mut-EDGE-015 2d68f36e
    bash $H/run.sh multi control  $A/multi-control     # parts A, A5 on the mutant
    bash $H/run.sh single control $A/single-control

Each run makes its own fresh cluster and removes it; `check.py` takes `--mode multi|single`, `--control`, `--seed`. Product exit codes 0 and 0, control exit codes 1 and 1.

## Verdict

PASS, with a reading. On a live cluster of three voters, in place of the simulated one: an app that leaves every collection out, then the same app with all 7 given empty (`routes`, `connects_to`, `volumes`, `labels`, `env`, `files`, `requires`), 3 times through different controllers, and in the reverse order, and one collection at a time. Every second deploy answered `unchanged` with the same revision, the same history and the same containers, and no Docker event (107 expectations, none failing). Two identical copies of an app with 1 route, 1 volume and labels, one redeployed with the three fields empty and the other with them omitted, read back equal, had the same pods removed and added, the same events and the same stored rows on the three controllers. On a fresh cluster of one machine `nca deploy -f` of a document with `"routes": []` exited 0 and the same document without the field was `unchanged` (17 expectations, none failing). The control that hashes an empty collection differently from an omitted one answers `updated` and fails.

Reading: an app has no `handlers` on 1.2, where a handler is a job with `on`; the record's `handlers=[]` is left out. `files`, `connects_to` and `requires` are judged in its place as collections of 1.2.

Seen and not judged: `on: []` of a job and `command: []` are refused, since both must be non-empty when given.
