# PYCOR-037: expectations, fixed before the first run

Record: "Deploy only upserts and remove deletes only what it names" (invariant, Python SDK). Product: daemon
`~/nca123/rel/nca-99c364ed` (commit `99c364ed`), Python SDK of this branch (`sdk/python/src`), admin API v3. Live cluster of 3
controllers (m1 `.11`, m2 `.12`, m4 `.14`) and a worker (m3 `.13`), prefix `nca-bl-pycor037`, subnet 172.31.242. Nothing below is
changed after a run; a failed expectation is reported as it is.

## How the record is read on 1.2.2

| The record says | Read on 1.2.2 as | Source |
|---|---|---|
| `cluster.deploy`, `apps.deploy`, `crons.deploy`, `connections.deploy`, `webhooks.deploy`, `prices.deploy` | `cluster.deploy(*resources)` with resources of the kinds `app`, `job`, `webhook`, `prices`, plus `machine_scale` (new in 1.2.2, deployed in the same batch and covered by the same sentence) | README table row "`apps.deploy`, `crons.deploy`, `webhooks.deploy`, `prices.deploy`"; v3.md "Declarations" |
| a connection A to B, `connections.deploy`, `connections.remove`, `connections.list` | a grant: `connects_to=["B"]` in the declaration of the source A (an app or an ordinary job). There is no collection. `connections.list` is read as `apps.sources(target)` (source kind, id, protocol) and the `connects_to` of every declaration. `connections.remove` is a deploy of the source with the grant left out ("Replacing the source's list revokes omitted grants") or `apps.remove(target, disconnect=True)` | README table row `Connection(a, b)`; plans/1.2.0/networking-and-storage.md; release-1.2.md |
| a cron, `crons.deploy`, `crons.remove`, a cron whose `app_id` is A | a job with a `schedule` (`Job(schedule=...)`), `cluster.deploy(Job)`, `jobs.remove`. A job has no `app_id`: the only reference a job holds to an app is a `connects_to` grant, so "a cron whose `app_id` is A" is read as a scheduled job with `connects_to=["A"]` | README table rows `Cron(...)`, `Connection(a, b)`; v3.md "App and job" row |
| `registries.list`, a registry login, `registries.remove` of an unknown host | NOT COVERED. The collection is gone (1.2.2 removes it, every method on `/v3/registries` answers 404). A login now lives inside `PrivateImage(...)`; this fixture registry needs none and no image of this check is private. The part of the record about registries is left out of the judgement and named in the note (README: "a part of a record that describes something 1.2 removed on purpose ... is left out"). The secret of the record stays: `secrets.list` is part of every snapshot | README row `registries`; release-1.2.2.md |
| `apps.remove` returns `None` for a missing app, "changes nothing" | `apps.remove` returns the list of changes made in the same commit; it is empty for a missing app. Nothing changes and no error is raised | README row PYEDGE-009 |
| "A while the connection exists raises `ConflictError`" (A is the source of the connection A to B in the record) | See "Which rule refuses" below: on 1.2 removing a **source** never conflicts, it removes its own grants. The conflict is for a **target** that a grant still names. So the refused app of this check is the target of a grant (record's A, the app with the volume, is the target `p37a`; the sources are `p37b` and the job `p37j`) | plans/1.2.0/networking-and-storage.md, v2.md row `DELETE /v2/apps/{app_id}` |
| `retain=True` volume "listed by `volumes.list` as `retained`", persistent volume | `Volume(type="local", retain=True)`; `volumes.list(app_id=)` gives `VolumeStatus.state == "retained"` | README row "persistent volume that is local to a machine"; RES-018 row |
| `expected_revision`, "revision unchanged" | `cluster.status().revision` before and after ("Revision counts committed changes to desired state") | README; `status.py` `ClusterStatus` |

### Which rule refuses an app that a grant or a job still names

The wire answer is `DELETE /v3/apps/{id}` (v3.md "Routes and authorization", row "Removal"). v3.md keeps the previous rules for what it
does not restate ("Keep the previous transport rules (v2.md) ..." and the 1.2 conflict row). The deciding sentences are:

1. v2.md, table row `DELETE /v2/apps/{app_id}`: "`409` while a connection or cron references the app (message lists them)", and
   `ConflictError` is "reference that prevents removal" (v2.md section 6.2, row 409 `conflict`). v3.md names it again for a source:
   release-1.2.md: "Check `cluster.apps.sources(id)` before removing a target. Removing a referenced target requires explicit
   disconnection."
2. plans/1.2.0/networking-and-storage.md (the 1.2 text of this rule): "Removing a source removes its grants. Removing a referenced target
   alone returns a conflict listing sources. `cluster.apps.remove("db", disconnect=True)` explicitly removes incoming grants and the
   target together, checking authority over all affected declarations, versioning each changed source and reporting the edits."
3. v3.md "Routes and authorization", row Removal: "`DELETE /v3/apps/{id}` with optional `?disconnect=true`".

Without `disconnect`: an app that is the target of a grant of any app or ordinary job is refused (`ConflictError`, status 409, code
`conflict`), nothing changes. With `disconnect=True`: the grants are removed from the declarations that own them and the app is removed in
one commit; the answer is the list of `Change` (one `update` per changed source declaration). A source is never refused for its own grants.

## Resources of the check (names carry the tag `p37`)

`p37a` App with routes `["p37a.example.test"]` (`Route(https=False)`), volumes `/keep` (`local`, 64 Mi, `retain=True`) and `/drop` (`local`,
64 Mi, `retain=False`); data is written by the pod's command at the first start only (`test -f f || echo text > f`), and read back.
`p37b` App with `connects_to=["p37a", "p37d"]`, route `p37b.example.test`, volume `/bdata` (`local`, `retain=True`), data written.
`p37c` App with env `TOKEN=Secret("pycor037-key")`, volume `/cdata` (`local`, `retain=False`), data written. `p37d` App, nothing else.
`p37e` App created later by a subset deploy. Job `p37j` with `schedule="0 3 29 2 *"` (never due during the run), `connects_to=["p37d"]`.
Webhook `p37w` (events `["machine.lost"]`, changed in S4 to `["machine.lost", "machine.suspected"]`: types the run never causes; secret reference `pycor037-key`). A `PriceSheet` and a `MachineScale(min=0, max=4)`. A secret
`pycor037-key`, and one certificate (`certificates.add`, self-signed for `p37.example.test`, made in a temporary directory that is removed).
All pods use the fixture busybox image with `reserved_cpu=0.1`, `reserved_memory="32Mi"`, `stop_timeout="1s"`.

## The snapshot

`snapshot()` reads the whole cluster and flattens it to `key -> text`. The owner of a key is the resource it belongs to.

- `status/revision`.
- `apps/<id>`: `to_dict()` and `version` (owner the app). `app_status/<id>`: generation, state, desired, ready, running, pending, stopped.
  `pods/<id>`: sorted `(pod id, slot, generation, machine, state)`. `sources/<id>`: sorted `apps.sources(id)` (kind, id, protocol).
- `jobs/<id>`: `to_dict()`, `version`, `paused`, `incarnation`; `runs/<id>`: the number of runs. `webhooks/<id>`: `to_dict()`, `version`.
- `secrets/<name>`: version. `volumes/<app>/<name>/<slot>`: id, state, machine, backing, size, message (every row of `volumes.list()`,
  retained ones included). `prices`: `to_dict()` and `version`, or `none`. `machine_scale`: min, max, workers, joining, `version`, or `none`.
  `certificates/<id>`: domains, expiry, routes.
- `container/<machine>/<name>`: `id|image|state` of every container of every machine's inner Docker (`docker ps -a --no-trunc`). The
  owner of `nca-<app>-...` is the app; any other container is `infra`.
- `file/<machine>/<path>`: `sha256` of every regular file under `/var/lib/nca/volumes` of every machine, except the directories that start
  with `_` (ephemeral and mount scaffolding). The owner is the first directory under `volumes/`, the app. `dockervol/<machine>`: the
  inner Docker's `docker volume ls` (owner `infra`).
- `route/<app>/<ip>`: the HTTP status and the first 16 bytes of the body of `GET /` with `Host: <app>.example.test` against port 80 of m1
  and of m2.

A **settled snapshot** is the first of two snapshots 6 s apart that are equal (at most 150 s). A step compares the settled snapshot
before it with the settled snapshot after it. A key **changed** when it differs, appeared or disappeared. `infra` keys are compared too but
judged apart (X2 below), because the proxy and the DNS may legitimately reload.

## Expectations

Preconditions (a failure here stops the run and is reported as a fault of the setup, not of the record):
P1 4 active machines, 3 voters, quorum. P2 the setup batch (all of the above in one `cluster.deploy`) commits and every app is `ready`.
P3 on disk the four files hold the text written (`keep`, `drop`, `bdata`, `cdata`), on the machine `volumes.list` names for the slot.
P4 `apps.sources("p37a") == [p37b]`, `apps.sources("p37d") == [p37b, p37j]`. P5 both routes answer 200 with body `ok` on m2 (route
sentence is "not observed" otherwise).

A deploy of a subset (sentence 1 of the record). In each step the changed keys of every owner but the named one must be empty:

| Step | Call | Named owner | Other owners |
|---|---|---|---|
| S1 | `cluster.deploy(p37a')`, one literal env value changed, wait ready | `p37a` (its `apps/` spec and version rise, a new generation, a new container, the old one gone) | `p37b`, `p37c`, `p37d`, `p37j`, `p37w`, secrets, volumes, files, prices, machine scale, certificates, routes of the others, containers of the others: no key changed. The data of `keep` and `drop` and their volume rows are unchanged (a rollout keeps volumes) |
| S2 | `cluster.deploy(p37e)` (create) | `p37e` (created) | no key of any other owner changed |
| S3 | `cluster.deploy(p37j')`, command changed | `p37j` | no other key |
| S4 | `cluster.deploy(p37w')`, events changed | `p37w` | no other key |
| S5 | `cluster.deploy(PriceSheet')`, rates changed | `prices` | no other key |
| S6 | `cluster.deploy(MachineScale(min=0, max=5))` | `machine_scale` | no other key |
| S7 | `cluster.deploy(p37a')` again, unchanged | nothing | no key changed, `status/revision` equal ("a no-op keeps its revision") |

In S1 to S6 `status/revision` rises by exactly 1 (X1, extra: the record does not name the number) and the version of the named resource
rises. The resources that were not named are also read with their own getters (`apps.get`, `jobs.get`, `webhooks.get`, `secrets.list`,
`prices.get`, `machine_scale.get`, `apps.sources`): the snapshot already holds the same values, so this is the same evidence.

`apps.remove` (sentences 2 and 3). `RECORD` is the client that goes through the recording proxy (every request it makes is logged with
method, path and status); the SDK client of the other calls is direct.

| Step | Call | Expectation |
|---|---|---|
| R1 | `apps.remove("p37c")` | returns a list, empty (`p37c` has no incoming grant); the changed keys are all of owner `p37c` (app, status, pods, container, its `cdata` volume row and file; the route none); nothing else changes, in particular secret `pycor037-key` keeps its version, and `keep`, `drop`, `bdata` rows and files are unchanged. `status/revision` +1. Within 150 s `cdata` is gone from `volumes.list()` and from the disk (`retain=False`) |
| R2a | `apps.remove("p37a")` through `RECORD`, with `p37b` granting it | raises exactly `ConflictError`, `status == 409`, `code == "conflict"`, message is non-empty and contains `p37b`; the proxy log has exactly 1 request, `DELETE /v3/apps/p37a`, status 409, and no other write; the settled snapshot after is equal to the one before in every key including `status/revision` |
| R2b | `cluster.deploy(p37j'')` adds `connects_to=["p37a","p37d"]`; then `apps.remove("p37a")` through `RECORD` | the deploy changes only keys of owner `p37j` and `sources/p37a` (it gains `p37j`), revision +1. The removal: `ConflictError` as R2a, message contains `p37j`, 1 request, snapshot equal |
| R2c | `cluster.deploy(p37b')` with `connects_to=["p37d"]` (grant to `p37a` left out); `apps.remove("p37a")` through `RECORD` | the deploy changes only keys of owner `p37b` and `sources/p37a` (it loses `p37b`). Extra (X1b, not gated by the record): the container id and the generation of `p37b` are the same after, because a change of `connects_to` is not a rollout. Now only the job names `p37a`: `ConflictError`, message contains `p37j` and not `p37b`, 1 request, snapshot equal. This is the "cron whose `app_id` is A" sentence |
| R2d | `apps.remove("p37d")` through `RECORD` (grants from `p37b` and `p37j`) | `ConflictError`, message contains `p37b` and `p37j`, 1 request, snapshot equal |
| R3 | `apps.remove("p37d", disconnect=True)` through `RECORD` | returns exactly 2 `Change`: `(update, app, p37b)` and `(update, job, p37j)`, each with `diff["connects_to"]` whose `after` lacks `p37d` (the job keeps `p37a`, `p37b` has `[]`), `requires_rollout == False`; 1 request, status 200. Changed keys only of owners `p37d` (removed), `p37b` (spec, version), `p37j` (spec, version), `sources/p37d`; `status/revision` +1 (one commit); the pods and containers of `p37b` are unchanged ("No source container generation is changed"); the version of each of the two sources rises by 1 |
| R4 | `cluster.deploy(p37j''')` with `connects_to=[]`; `apps.sources("p37a") == []` | changes only keys of owner `p37j` and `sources/p37a` (the grants were the connection and the cron of the record, removed) |
| R5 | `apps.remove("p37a")` through `RECORD` | returns a list, empty (no grant to revoke), 1 request, status 200. Changed keys only of owner `p37a`: app, status, pods, container, route, volume `drop` (gone) and file `drop`, volume `keep` stays and is `retained`, file `keep` has the same sha256 as before. Nothing else changes: `p37b` (including its route, its volume `bdata` and file, its container id), `p37e`, `p37j`, `p37w`, secret, prices, scale, certificate. `status/revision` +1. Settled within 150 s |
| R5v | after R5, `volumes.list(app_id="p37a")` | exactly one row, `name == "keep"`, `state == "retained"`, `slot` 0; no row named `drop` in `volumes.list()` (any state). On the disk of the machine of that row: the `keep` file is present with the text written, the `drop` directory is absent. `dockervol` and the file keys of `bdata` unchanged. The route of `p37a` no longer answers 200 `ok` (m1 and m2) while `p37b`'s still does |
| R6 | `apps.remove("p37a")` a second time, through `RECORD` | returns a list, empty; raises nothing (no `NotFoundError`); 1 request, status 200 (not 404); the settled snapshot is equal in every key and `status/revision` is equal. The same for `apps.remove("p37zz")` that never existed |

Extras (reported, but not sentences of the record): the removals of a job, a webhook, the price sheet and the machine scale delete only
themselves.

| Step | Call | Expectation |
|---|---|---|
| X3 | `jobs.remove("p37j")` | changed keys only `jobs/p37j`, `runs/p37j`, `sources/*` that listed it; revision +1 |
| X4 | `webhooks.remove("p37w")` | only `webhooks/p37w`; secret `pycor037-key` keeps its version |
| X5 | `prices.remove()` | only `prices` |
| X6 | `machine_scale.remove()` | only `machine_scale` |

X2: across all steps no `infra` container (proxy, DNS) is recreated (the container id of every infra key is the same) and no
`dockervol` key changes. X1: revision +1 in S1 to S6, R1, R3, R5 and in the deploys of R2b, R2c, R4.

## Negative control

The SDK has no prune flag, so `mutate.py` patches a COPY of the SDK (`cp -rL` of `sdk/python/src` into `~/nca123/rel/mut-PYCOR-037`):
after a committed `cluster.deploy` the copy lists `apps.list()` and removes (with `disconnect=True`) every app that the call did not
name, which is what a build whose deploy of a subset sends a prune flag would do. It stands for "the record's build". The same check runs
against the real daemon with that copy (`--sdk`), on a new cluster of the same prefix, with `--until S1`: the setup batch names every
resource so nothing is pruned; S1 deploys `p37a'` alone. Expected: the control FAILS S1, with `p37b`, `p37c`, `p37d` removed (the key
`apps/p37b`, `apps/p37c`, `apps/p37d` disappear and their containers, volume rows and routes), and the check prints the failed
expectations. The control stops after S1 because the state that later steps need is gone. The check run on the real SDK must pass S1.

## Runs

One full run (all steps) with the real SDK. One control run (setup and S1) with the mutant. A part that fails for a fault of the
harness is rerun once and the rerun is named in the note. The load average and the time are recorded at the start and the end of each.
