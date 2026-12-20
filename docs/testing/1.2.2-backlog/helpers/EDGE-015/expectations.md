# EDGE-015 expectations, fixed before the first run

Record: "Empty collections equal omitted ones". Product: `~/nca123/rel/nca-2d68f36e` (sha256 `a7b7366b...`), tree `2d68f36e`.
Nothing below was changed after a run.

## Reading of the record on 1.2.2 (set down before the run)

| The record says | Read as | Source |
|---|---|---|
| `apps.deploy(app)`, `Deployment.action` | `POST /v3/deploy` with one `app` resource (raw JSON through the SDK transport, so the body is exactly the text written here) and `cluster.deploy(App)`; `action` of the answer / of `Deployment` | table of the README |
| `apps.get()` | `GET /v3/apps/{id}` and `cluster.apps.get(id)` | table |
| `PodSpec.env={}` | flat `env: {}` of the app | table, row `App(pod_spec=PodSpec(...))` |
| `nca app deploy -f` | `nca deploy -f FILE` on the machine (socket); the document is `{"resources":[{"kind":"app","spec":{...}}]}` | table, v3.md "Command line" |
| "simulated cluster, 3 voters", fake runtime counters | the live cluster, 3 controllers (m1, m2, m4, voters) and a worker (m3); the runtime counters are Docker's own event stream on every machine | `briefs/INPROCESS.md` |
| "no new revision", "revision is unchanged" | the answer's `revision` equals the revision of the first deploy and the cluster revision (`/v3/cluster/status`) before and after; the app's `version` and its `history` length do not move | v3.md "A no-op keeps its revision" |
| `handlers=[]` | **not covered by any table.** An app has no `handlers` member on 1.2.2; an event handler is `Job(on=[...])` (row `Handler(event, ...)` in an app). The daemon refuses the key `handlers` of an app (`daemon/src/v3.rs`, "unsupported field"). Observed and reported, not judged as a sentence of the record; the mapped job field `on` is observed the same way | README rule on removed parts |
| every collection | every list or map member of the 1.2.2 app declaration that may be empty: `routes`, `volumes`, `labels`, `env`, `files`, `requires`, `connects_to` (7). `command` is a list too, but v2.md section 7.1 says "non-empty list of strings when given", so `command: []` is not an empty collection of the record; it is observed once with a preview (`dry_run`) and not judged | v2.md 7.1, v3.md "Declarations" |

Definitions of "equal", fixed now:

* Two app documents are equal when, after removing `id`, `version` (read metadata, `Exclude read metadata from writes`) and the domain of a route (a domain belongs to one app), the JSON values are equal (object member order is not significant).
* "Same pods removed or kept": the number of containers of the app that are present before and after the redeploy with the same Docker container id (kept), the number whose id is gone (removed) and the number of new ones, are equal for both copies, the pod counts are equal and the pod `generation`s are equal. Machine ids are not compared (the scheduler decides).
* "Same events committed": the multiset of event `type` of the events whose `app_id` is the copy and whose id is above the cursor read just before the redeploy is equal for both copies; the `app.updated` event has the same `requires_rollout` and the same `generation` increase.
* Stored state: `app_decl.declared` of the copy read with `sqlite3 -readonly` from `/var/lib/nca/state.db` of each of the three controllers. Equal across controllers byte for byte (also `normalized_hash`, `revision`); equal across the two copies after the member `id` is replaced.

## Part A, cluster of 3 controllers (m1, m2, m4) and a worker (m3), parts run through each controller

A1 (3 runs, scale 2, controller pairs leader to follower 1, follower 1 to follower 2, follower 2 to leader; the leader is read from `/v3/cluster/status`): deploy the app document that leaves all 7 collections out, then the same document with all 7 given empty.
* A1.1 first answer `action` `created`.
* A1.2 second answer `action` `unchanged`, `changes` `[]`, `revision` equal to the first answer's revision and to the cluster revision before and after; the answer of the SDK object (`Deployment`) equals the raw answer.
* A1.3 after 6 s: `apps.get` body (all members, version included), history (1 entry), pods (ids, generations), the event list (all pages, ids) and the container ids and start times of the 2 pods are as before the second deploy; 0 Docker lifecycle events (`create start die kill stop destroy restart pause unpause oom`) on the 4 machines in the window; 0 manifest or blob requests to the registry in the window.

A2 (reverse order, 3 runs): empties first, omitted second, then the empties again: second and third answers `unchanged` with the same readings as A1.2 and A1.3.

A3 (7 apps, scale 0, one collection at a time): the app with that one collection given empty after the app that leaves it out: `unchanged`, revision equal, history 1 entry, no new event.

A4 (SDK): `App.from_dict` of both documents compares equal, has equal `to_dict()` and hash; the `cluster.deploy` of the second after the first is `unchanged`. Also observed: the SDK itself writes every collection (`to_dict` fills defaults), so over the SDK the two forms are one wire document.

A5 (observations, no expectation of the record): app `handlers: []`; app `command: []` (preview); manual job with the collections `env labels files requires connects_to` given empty after the same job leaving them out (expected `unchanged`, by analogy, not a sentence of the record); job `on: []` after the job leaving `on` out (observed).

## Part B, two copies (3 controllers), two pairs

Pair 1 (`retain` true, copy X given `routes: []`, `volumes: {}`, `labels: {}` first, copy Y with the three members removed second) and pair 2 (`retain` false, order swapped: omitted copy first). Each copy: scale 2, 1 route, 1 `local` volume of 64Mi, 2 labels. The controller of each call is drawn with `random.Random(SEED)`; SEED is written in the results.
* B1 before: the two copies are equal (definition above) and both ready with 2 pods.
* B2 both redeploys answer `action` `updated`; their `changes` have the same (action, kind, requires_rollout) triples.
* B3 after settling (ready, container count equal to desired, no event for 6 s): `apps.get` equal on both copies (routes `[]`, volumes `{}`, labels `{}`); history equal (2 entries each, specs equal after `id`).
* B4 kept, removed and new containers equal; pod counts and generations equal.
* B5 Docker lifecycle events by action equal for both copies (events of the containers named `nca-<app>-...`).
* B6 `GET /v3/volumes?app_id=` equal as a multiset of (name, slot, state, backing): retained in pair 1, none left in pair 2.
* B7 events committed equal (definition above).
* B8 stored state equal as defined above.

## Part C, 1 VM, fresh cluster (one machine: `nca init`, nothing joined)

* C1 `nca --json deploy -f` of the document with `"routes": []` (and no other collection) exits 0, answer `action` `created`.
* C2 the same document with the member removed: exit 0, `action` `unchanged`, `changes` `[]`, `revision` equal to C1's; cluster revision equal; the container id of the pod is the same and Docker saw 0 lifecycle events on the machine in between.
* C3 reverse (second app): without the member first (`created`), with `"routes": []` second (`unchanged`).
* C4 text output (no `--json`) of an unchanged deploy: exit 0 and the word `unchanged`.
* C5 all 7 collections empty against the app that leaves them out: `unchanged`.

## Negative control

`helpers/EDGE-015/empty-differs-from-omitted.patch` (two places, `daemon/src/api/v2/batch.rs` and `daemon/src/state/deploy.rs`): the API node marks the hash of a declaration in which a collection is given empty, the state machine's no-op comparison reads the marker, so an empty collection is a different declaration from an omitted one. Expected: with `--control` the same check fails A1.2 and A2 (`updated`, revision plus one, `app.updated` event) on the cluster of 3 controllers, A3 and A4, and C2, C3, C4 and C5 on the 1 VM. The stored `declared` of both forms stays equal, so B3 and B7 cannot tell this mutant apart; part B is not run on the mutant.
