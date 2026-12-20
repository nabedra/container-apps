# EDGE-202: expectations, written before the counted run

Record text: `python3 ~/nca123/bin/show.py EDGE-202`. Product: `nca 1.2.2`, release binary `nca-2d68f36e` (sha256 starts `a7b7366b`), commit `2d68f36e`. Cluster: 4 Docker machines, controllers m1, m2, m4 (3 voters), worker m3.

## How the record is read on 1.2.2

The task named an earlier reading ("in-process fake runtime; base app with 40 equivalent variants and 25 differing variants; a raw-JSON-text mutant; 20 seeds"). The record itself agrees: 40 equivalent variants, 25 different variants, 20 seeds, a build that compares the raw submitted JSON text.

| The record says | Read on 1.2.2 as | Source |
|---|---|---|
| in-process cluster, fake runtime | the live cluster with its 3 controllers; "container IDs" are the Docker containers of the app on the 4 machines, and "no start or stop" is read from the Docker event stream of every machine | `briefs/INPROCESS.md` |
| `cpu`, `memory` | `reserved_cpu`, `reserved_memory` | README table |
| `PodSpec`, `pod_spec` | the flat fields of `App` and `Job` | README table |
| `apps.deploy` | `Cluster.deploy`; "unchanged" is `Deployment.action == "unchanged"` with `changes == []` | README table, `docs/api/v3.md` section on deploy |
| revision | the cluster revision (`status().revision` and `Deployment.revision`); generation is `apps.status(id).generation`; the version of the declaration is `apps.get(id).version` | `docs/api/v3.md` |
| `handlers` of an app | an event job: `Job(on=[...])`. "Order of handlers" is the order of the event patterns of `on` and the order of the jobs inside one `deploy` call. "An empty collection of handlers" is a job without `on`. A written `"on": []` is not an empty collection on 1.2.2 (the daemon answers `invalid`, "provide one or more event patterns", seen while exploring); it is observed as a fact, and no sentence rests on it | README table (`Handler` to `Job(on=...)`); not covered by any table |
| `https=True` | a route with `https=true` makes the ingress ask a certificate authority (ACME), which this run must not do (`https=False` or `"internal"` only). So `https=True` is **not** committed anywhere. The sentence is observed on previews only (`dry_run`): the preview of an app with the route `https=True` stated and the same with `https` omitted give the same `changes` (diff). This is weaker than "unchanged" and is reported as such | the task rules |
| `max_memory` none against set | `max_memory` null against `512Mi` (above `reserved_memory`) | |
| "a `Secret` reference against the same text as a plain string" | `env["S"]` plain text `"e202sec"` against `Secret("e202sec")`; the secret `e202sec` exists | |
| `Change.diff` | `Change.diff`: keys such as `reserved_cpu`, `env["A"]`, `labels["tier"]`, `command[1]`, `routes[2]`; for a route the change is of kind `route` (resource_id `domain/path`) | seen while exploring |
| "pod-spec fields" | `image`, `command`, `env`, `files`, `reserved_cpu`, `reserved_memory`, `max_cpu`, `max_memory`, `stop_timeout`, `port`, `metrics_port`, `health` | `daemon/src/state/deploy.rs` header (a pod's generation bumps only when its container view changes) |

Fields that the record names for neither true nor false (`scale`, `connects_to`, `max_runtime`, `requires`, `volumes`, a job's `on`): the flag is recorded and not judged.

Sentences of the record that are about `usage.query`, `usage.costs`, prices or price sheets: there are none. Nothing is left out for release 1.2.3.

## Apps and jobs of the run (every id starts with `e202`)

- `e202r` (rich base, **scale 1**, a running pod): `command` `["httpd","-f","-p","8080","-h","/tmp"]`, `stop_timeout` `1s`, `env` `{"A":"1","B":"2","S":"e202sec"}`, `labels` `{"tier":"x","z":"y"}`, `files` `{"/etc/e202a":"1","/etc/e202b":"2"}`, `volumes` `{"/scratch": Volume("scratch"), "/cache": Volume("cache")}` (ephemeral), `routes` `e202r-a.example.test/` (`https=False`) and `e202r-b.example.test/x` (`https="internal"`), `connects_to` `["e202t"]`, all else default.
- `e202z` (defaults base, **scale 1**, a running pod): the same command and `stop_timeout`, every other field omitted (so all defaults: `port=8080`, `reserved_cpu=0.25`, `reserved_memory="256Mi"`, `scale=1`, empty collections).
- `e202t` target (scale 0, `port` 8080). `e202u` quantities base (scale 0, `reserved_cpu=1`, `reserved_memory="512Mi"`, `max_cpu=2`, `max_memory="1Gi"`, `stop_timeout="30s"`). `e202i` image base (scale 0, `busybox:stable`), `e202l` image base 2 (scale 0, `busybox`). `e202j` event job (`on` two patterns, `env`, `labels`), `e202j2` a second event job, `e202m` a manual job. `e202d` different-variants base (scale 0, same fields as `e202r` apart from the ids of the routes). `e202s01`..`e202s20` seed apps (scale 0). `e202mNN` mirror apps (see (1), direction 2; scale 0 except mirrors of variants that omit or state `scale`, which are scale 1).

## Definitions fixed before the run

- **Controllers:** m1, m2, m4. The leader is read from `status().leader_id` at the start and written into the log. Every call goes to a controller drawn from the seed (a follower forwards to the leader).
- **Unchanged call** (U): `Deployment.action == "unchanged"` and `changes == []` and `Deployment.revision == R` and `status().revision == R`, where `R` is the cluster revision read just before the call. For an app that exists, also `apps.get(id).version` and `apps.status(id).generation` equal what they were before the call.
- **No container change in a block** (for the live apps `e202r` and `e202z`): the set of `(name, container id)` of containers whose name starts with `nca-e202r-` or `nca-e202z-`, read with `docker ps -a --no-trunc` on each of the 4 machines, is equal before and after the block, and `docker events --since T0 --until T1 --filter type=container` of each of the 4 machines lists no event of those names in the block (the block's window plus 1 s). `apps.pods` of each (id, slot, generation, machine, state, ready) equal before and after.
- **Stored state identical** (for blocks of unchanged calls and for the refused sends of (4)): as in EDGE-204, the hash and the row count of every table of `state.db` on each of the 3 controllers, except `applied`, `idempotency`, `deployment`, `usage_*`, `shortage`, `machine_idle_episode`; `event` without `capacity.needed` and `machine.idle`; `state_meta` without `event_seq`, `shortage_seq` and `deployment_seq`. `deployment` and `deployment_seq` are excluded because every deploy call, also an unchanged one, writes one `deployment` receipt (`daemon/src/state/deploy.rs`, header item 7; seen while exploring): the check is that each controller gained exactly as many `deployment` rows as the block made calls, and that no other table changed. A dump is taken only after two equal dumps 3 s apart. The API state (cluster revision, every app with version, status and pods, every job and run, secrets, volumes) read through one controller, equal.
- **Both directions** of a variant pair `(B, V)` (B the base form, V the variant): direction 1: B is stored (the base app), V is deployed over it, then B again over the unchanged state; direction 2: a mirror app is created from V, then B (with the mirror's id) is deployed over it. All four calls are unchanged calls (the creation excluded).

## Expectations

- **E1 set-up:** 4 active machines, 3 voters, a quorum; `e202r` and `e202z` have a ready pod.
- **E2 (1) equivalent variants:** at least 40 variants (a variant is one way of writing the declaration of a base that differs from the base's own text). Each variant is sent as an SDK `deploy` where the SDK can write it, and as raw JSON through `POST /v3/deploy` where its wire text differs from the base's (omitted fields, units, key order, `1` against `1.0`, `{}` against omitted, image spelling). Groups: Z (defaults and empty collections, base `e202z`), R (orders, units and spellings, base `e202r`), U (quantities, base `e202u`), I (image spellings, bases `e202i`, `e202l`), J (jobs: order of `on`, defaults, order of jobs in one call). Every call of every variant in both directions is an unchanged call; the blocks of the live apps have no container change and an identical stored state. Expected count: at least 40 variants, every call true.
- **E3 (1) 20 seeds:** seeds 1 to 20. Seed `s` draws (`random.Random(s)`) 8 env keys with values, 5 labels, 5 routes (`e202s<ss>-r<i>.example.test`, path from `/`, `/a`, `/b/c`, `/d`, `https=False`), and 6 further orderings of each; it deploys the first order (created), then the 6 others (3 by SDK with the collections in that order, 3 by raw JSON with the keys of every object in that order), each through a controller drawn from the seed. Every one of the 6 calls of each of the 20 seeds is an unchanged call, and the stored declaration (`apps.get`) after them equals the one after the first. 120 calls.
- **E4 (2) different variants:** at least 25 variants, each deployed over the stored base (`e202d`, scale 0, then base again): `updated`, `status().revision` rises by exactly 1 (also when the change lists two entries), `apps.get(id).version` rises by 1, at least one `Change`, and **every key of every `Change.diff` of the call starts with one of the variant's expected field names** and at least one does (the table below; for the image the keys `resolved_images[...]` are also allowed). `requires_rollout` is true for every change of a pod-spec variant and false for every change of a labels or routes variant; for the other variants the flag is written down and not judged. After the base is deployed again the state equals the base's (`apps.get` equal; revision +1).

  | variant | expected diff field name(s) | flag expected |
  |---|---|---|
  | command argv reordered (`["httpd","-f","-p","8080","-h","/tmp"]` to `["httpd","-p","8080","-f","-h","/tmp"]`) | `command` | true |
  | command argument appended | `command` | true |
  | command removed (None) | `command` | true |
  | env value changed (`A`) | `env["A"]` | true |
  | env key added (`C`) | `env["C"]` | true |
  | env key removed (`B`) | `env["B"]` | true |
  | env `S`: `Secret("e202sec")` against the text `"e202sec"` | `env["S"]` | true |
  | env value changed by one character case (`"1"` to `"1 "`) | `env["A"]` | true |
  | `reserved_cpu` 0.25 to 0.26 | `reserved_cpu` | true |
  | `reserved_memory` 268435456 to 268435457 (one byte) | `reserved_memory` | true |
  | `max_memory` none to `512Mi` | `max_memory` | true |
  | `max_cpu` none to 0.5 | `max_cpu` | true |
  | image tag (`busybox:stable` against the fixture image) | `image` | true |
  | `stop_timeout` `1s` to `2s` | `stop_timeout` | true |
  | `port` 8080 to 8081 | `port` | true |
  | `metrics_port` none to 9100 | `metrics_port` | true |
  | `health` none to `/h` | `health` | true |
  | `files` one value changed | `files["/etc/e202a"]` | true |
  | `files` one added | `files["/etc/e202c"]` | true |
  | label value changed / key added / key removed (3 variants) | `labels[` | false |
  | route added / removed / domain changed / path changed (4 variants) | `routes[` | false |
  | route `https` False to `"internal"` | `routes[` | false |
  | volume added | `volumes[` | not judged |
  | `scale` 1 to 2 | `scale` | not judged |
  | `connects_to` one more | `connects_to` | not judged |
  | `max_runtime` set | `max_runtime` | not judged |
  | `requires` set | `requires` | not judged |
  | job: env value, `command` reorder, a label, one more pattern in `on`, `on` replaced (5 variants) | `env[`, `command`, `labels[`, `on` | not judged |

  Reordering `command` argv produces a rollout: the flag is true (E4) and, on the live app `e202r`, the pod's container is replaced (the container id of `nca-e202r-` changes and the new pod is ready within 60 s). On `e202r` also: an env value change replaces the container (flag true); a label change and a route addition replace nothing (flag false, same container id after the call, 10 s later also).
- **E5 (3) round trip:** for each of the apps and jobs built by the run (at least 25, among them `e202r`, `e202z`, `e202u`, `e202i`, `e202d`, 20 seed apps, `e202j`, `e202m`), `App.from_dict(app.to_dict())` (`Job.from_dict` for jobs) deployed over the original is an unchanged call. Also `from_dict(to_dict())` of the declaration read back with `apps.get(id)` for `e202r`, `e202z` and each seed app is an unchanged call.
- **E6 (4) unknown field:** raw `POST /v3/deploy` through each of m1, m2, m4 for 7 documents: an unknown field in an app, in a route of an app, in a volume of an app, in a job, in the envelope next to `resources`, in an item next to `kind` and `spec`, and in a batch whose first resource is a valid changed app and whose second has an unknown field. Each answer is `400` with `error.code` `invalid`, an `error.path` ending in the unknown field's name and a message containing `unknown field`. After each send the API state and the stored state of all 3 controllers are identical to the state before (21 of 21), in the batch case also the valid first resource is not committed. The SDK side: `App.from_dict` and `Job.from_dict` with an unknown field (also nested) raise `ValidationError` with code `invalid` and the path of the field, and nothing is sent.
- **E7 `https=True`:** the previews are equal (`changes` equal as JSON) for an app with the route `https=True` stated through the SDK, and the same through raw JSON with `https` omitted. Not an unchanged call; see the reading above.
- **E8 hygiene:** no secret value in any file of the evidence: the value of `e202sec` is made up for the run (`e202-` plus 16 random hex characters), held in memory, and the harness scans its own output for it.

## Negative control

Build `mut-EDGE-202`: `helpers/EDGE-202/raw-json-text-hash.patch` at `2d68f36e`. `AppDecl` carries the JSON text of the submitted resource (`serde_json::to_string` of the spec as it was received, before normalization), and `deploy_apps` computes the no-op hash from that text instead of from the normalized declaration (`state/deploy.rs`, the line `let hash = effective_hash(...)`). The pins part of the hash is unchanged. The text is the re-serialization of the parsed JSON: the daemon keeps objects in a sorted map (`serde_json` without `preserve_order`), so the order of keys of an object and the white space of the request are lost before this point, and a pure key-order variant is not told apart by this mutant. That is the closest one-hunk build; it is not byte-for-byte the request. Jobs are not changed (their hash is computed in `decl_cron.rs`).

The same `check.py` on a new cluster with the mutant binary (a debug build). Expected: (1) fails: at least the variants that are written differently on the wire (omitted defaults, `1` against `1.0`, `"0.5Gi"` against bytes, image spelling, order of routes and of `files` entries that are lists or keyed differently) are not unchanged calls, and their revision rises. The other parts are expected to fail where they depend on unchanged calls (E3's later orders when they are written differently, E5 when the round trip differs from the original's text). E4 and E6 are expected to hold on the mutant.

## How the harness was made

The harness was developed on a cluster of this prefix that was thrown away (`live clean`) before the counted run; what it showed is written above (the `deployment` receipt, the diff keys, the readiness of a pod with a port, the refusal of `on: []`, the image spellings). The counted run is on a new cluster, with the whole `check.py` in one go. Raw data of the counted run: `calls.tsv` (one row per deploy call: part, variant, direction, form, controller, answer, revisions, load), `seeds.json` (every draw of every seed), `different.json`, `summary.json`, `run.log` (one line per expectation).

## What is run once

One counted run on the product and one run of the control. A part that fails is rerun once, only for a fault of the harness (said where it happens). No expectation is loosened after a failure.
