# PYCOR-035: expectations, fixed before the first run

Record: "An identical deploy is a no-op" (python SDK, admin API v3). The check is `check.py`; this file is committed before
the first run and is not edited after it. The cluster is the live fixture of `~/nca123/bin/live` (3 controllers m1, m2, m4,
one worker m3) on the release binary `nca-99c364ed`; the SDK is `sdk/python/src` of this clone, and the negative control is a
copy of it.

## Reading of the record (README table plus what the table lacks)

- `memory` is `reserved_memory`, `cpu` is `reserved_cpu` (table). `apps.deploy` is `cluster.deploy(...)` (table).
- The record's `status().revision` is read twice: `cluster.status().revision` (the cluster revision) and
  `apps.status(id).revision` (the app's revision). Both must be constant.
- "history length" is `len(cluster.apps.history(id))`. "generation" is `apps.status(id).generation`. "pod ids" is
  `[p.id for p in apps.pods(id)]`. "container ids" is the id of each inner-Docker container named `nca-<app id>-...` on the
  machines (read with `docker ps -a --no-trunc` inside the machine container). Not in the table, named here: in v3 a `Deployment`
  has `kind` `"batch"` and `resource_id` `app/<id>` for one app; the record's "action" is `Deployment.action`.
- "1 rollout" has no row in the table. It is measured as: `apps.status(id).generation` is 1 after the first deploy of a new app
  and unchanged afterwards, every pod carries that generation, and the event log after the deploy holds exactly one
  `pod.scheduled` per pod id, exactly one `app.created` and no `app.updated` of the app.
- "a build whose body carries a nonce" is an SDK copy (RULES.md: SDK record, the mutant is a patched copy, no Rust build).
- `reserved_cpu` as the string `"0.50"`: the contract (v3.md "CPU uses cores in increments of 0.001", the SDK
  `reserved_cpu: float`) gives a number, so the string is not a spelling the contract allows. It is not a variant: expectation
  S1 below says it is refused locally. The numeric spelling `0.50` of `0.5` is a variant.
- A route in a variant is a `Route` object with `https=False` or `"internal"`, never a plain string (a string route means HTTPS,
  which makes the ingress ask for a certificate for a name that does not exist).

## Declarations

Fixture image `I = 172.31.247.29:5000/live/busybox:stable`, command `httpd` (harmless to reorder). Base app `eq-a` (ids are
prefixed with the run tag): `command=["httpd","-f","-p","8080","-h","/tmp"]`, `env={"B":"2","A":"1","C":"3"}`,
`labels={"tier":"web","team":"core","zone":"a"}`, `reserved_cpu=0.5`, `reserved_memory="1Gi"`, three routes
`Route(D1, https=False)`, `Route(D1, path="/api", https="internal")`, `Route(D2, path="/x", https=False)`; every other field omitted.

## Expectations

**A1** (base): `cluster.deploy(base)` returns action `created`; the deployment becomes ready within 3 minutes (generation 1, 1 pod).

**A2** (20 identical redeploys, each a freshly built equal `App`, sent in turn to the three controllers m1, m2, m4): every one
returns action `unchanged` and `changes == []`, `Deployment.revision` equals the revision of A1, and after every one the snapshot
(cluster revision, app revision, generation, history ids, pod ids, container ids on the pod's machine) equals the snapshot after A1.

**A3** (20 spelling variants, listed below, one redeploy each, in turn to the three controllers): the same as A2 for each.

| id | variant of the base | the sentence that makes it equal |
|---|---|---|
| V01 | `reserved_memory="1024Mi"` (base `"1Gi"`) | v3.md: "sizes use bytes in canonical JSON"; v2.md section 8 step 2 "sizes as bytes" (1 Gi = 1024 Mi = 2^30 bytes) |
| V02 | `reserved_memory=1073741824` | same |
| V03 | `reserved_memory="1048576Ki"` | same |
| V04 | `reserved_memory="1.0Gi"` | same (v2.md section 1: `<number><unit>`, a whole number of bytes) |
| V05 | `reserved_cpu=0.50` (base `0.5`) | v3.md: "CPU uses cores in increments of 0.001"; v2.md section 8 step 2 "CPU as integer millicores" (500 millicores) |
| V06 | `port=8080` explicit | v3.md: "`port` defaults to 8080" |
| V07 | `scale=1` explicit | v2.md section 8 step 1 "Fill every default"; the record names `scale=1` |
| V08 | `max_cpu=0.5` | v3.md: "Each missing or null maximum uses that resource's reservation" |
| V09 | `max_memory="1Gi"` | same |
| V10 | `max_memory="1024Mi"` with `reserved_memory="1024Mi"` | same plus V01 |
| V11 | `stop_timeout="30s"` explicit | v2.md section 7 default of `stop_timeout` (30 s) and section 8 step 1 |
| V12 | `stop_timeout="30000ms"` | v2.md section 8 step 2 "durations as ms" |
| V13 | `env` given as `{"C","B","A"}` (reversed) | v2.md section 8 step 4 "`env` and `labels` by key" |
| V14 | `labels` given in reversed key order | same |
| V15 | `routes` in reversed order | v2.md section 8 step 4 "`routes` by `(domain, path)`" |
| V16 | `routes` rotated by one | same |
| V17 | `path="/"` spelled on the routes that have the root path | v3.md: "A string route means HTTPS at the root" (the root path is the default of `path`) |
| V18 | `health=None, metrics_port=None, files={}, requires={}, connects_to=[], volumes={}, max_runtime=None` explicit | v3.md: these are optional; v2.md section 8 step 1 "Fill every default" (empty map, null) |
| V19 | `command` as a tuple with the same elements | v2.md section 8 step 5 "`command` keeps order" (same order) |
| V20 | V01, V05, V06, V07, V08, V09, V11, V13, V14, V15, V17, V18 and V19 at once | each of the above |

Besides the verdict, the check records for each variant whether the JSON the SDK sent differs from the base's (`to_dict()` text):
a variant that reaches the daemon with the same bytes does not test the daemon's normalisation, and the note says so.

**A4**: `cluster.deploy(App(...))` with the argv `command` reordered (`["httpd","-p","8080","-f","-h","/tmp"]`) returns action
`updated`, a non-empty `changes`, a revision one above the earlier one; `apps.history` has 2 entries and the generation is one
above. Deploying that reordered app a second time returns `unchanged`.
**A5**: `cluster.deploy(cluster.apps.get(id))` (the stored declaration read back, from each of the three controllers in turn)
returns `unchanged`, `changes == []`, and the same constants as the state after A4.

**S1**: `App(..., reserved_cpu="0.50")` raises `ValidationError` with path `reserved_cpu` and sends no request (the contract
allows a number only).

**W1..W9 (beyond the record, reported apart)**: a second app `eqw` is deployed from raw JSON through the transport
(`cluster._transport.request("POST", "/v3/deploy", ...)`), so the daemon sees spellings the SDK would have normalised. Base: the
`to_dict()` of the base declaration (id `eqw`). Each variant: `unchanged`, no `changes`, same revision and snapshot as the base.
W1 env members reversed; W2 labels members reversed; W3 routes reversed; W4 routes rotated; W5 every optional key that holds its
default omitted (port, scale, max_cpu, max_memory, stop_timeout, health, metrics_port, files, requires, connects_to, volumes,
max_runtime); W6 route objects without `path`; W7 the members of the spec in reversed order; W8 `max_cpu` and `max_memory`
spelled out; W9 env, labels and routes reversed together with W5. Sentences: v2.md section 8 steps 1 and 4 and v3.md as in A3.
Recorded, not judged: the outcome of a raw `reserved_cpu` of `"0.50"` (string).

**D1..D6 (beyond the record, reported apart)**: app `eqd` with image `busybox:latest` (Docker Hub is reachable from the machines;
checked before). Variants of the image string: D1 `docker.io/library/busybox:latest`; D2 `DOCKER.IO/library/busybox:latest`
(upper-case registry host); D3 `docker.io/library/busybox`; D4 `library/busybox`; D5 `busybox`; D6 `docker.io/busybox:latest`.
Sentence: v2.md section 8 step 3 "add `docker.io/` for references without a registry host, `library/` for single-segment Docker
Hub repositories, and `:latest` when neither tag nor digest is given. Host lowercase." Each: `unchanged`, no `changes`, same
revision and snapshot. Sanity D7: `busybox:stable` returns `updated` (a different image is not hidden).

**K1..K5 (the record: concurrency)**: per round r = 1..5, a fresh app id, 8 threads, each with its own `Cluster`, thread i attached
to controller `[m1, m2, m4][i mod 3]`, released together by a barrier, each deploying an equal new app (`scale=2`, small resources).
K1 exactly 1 of the 8 receipts has action `created` and 7 `unchanged`, no exception; K2 the 8 receipts carry one revision, equal to
the cluster revision before the round plus 1 and to `apps.history(id)[0].id`; K3 `apps.history(id)` has exactly 1 entry when read
through each of the three controllers; K4 `cluster.status().revision` after the round is the one before plus 1; K5 one rollout:
generation 1 on every controller's reading, unchanged 6 s after the receipts, 2 pods with distinct ids all of generation 1, the
event log after the round holding exactly 2 `pod.scheduled` (the ids of the 2 pods), 1 `app.created`, 0 `app.updated` for the id,
and every `DeploymentStatus` of the 8 receipts naming generation 1. After the checks the app is removed and the cluster waits for
0 pods.

**J1..J4 (beyond the record, reported apart)**: the same with a manual `Job` (5 rounds, 8 threads): exactly 1 `created` and 7
`unchanged`; one revision for all 8 receipts equal to the cluster revision before plus 1; `jobs.get(id).version` and `.incarnation`
equal across the 3 controllers and equal to that revision; no run exists (`jobs.runs.list(job_id=id) == []`).

**B1..B4 (beyond the record, reported apart)**: the same with a batch of two apps `cluster.deploy(a, b)` (5 rounds, 8 threads):
exactly 1 `created` and 7 `unchanged`; the 8 receipts carry one revision equal to the cluster revision before plus 1 ("a changed
batch has one revision"); each app has history length 1 through each controller, generation 1, 1 pod, one `pod.scheduled` per
pod, one `app.created`, no `app.updated`.

**N (negative control)**: the same `check.py` on an SDK copy whose `Cluster.deploy` adds a label `nonce=<fresh random hex>` to the
body of every app and job, once per call. Expected: it exits non-zero, with failing A2, A3 and A5 expectations because the
redeploys return `updated`, and a failing K1. The expectations that do not depend on equality (A1, S1, the `updated` of A4) hold.

## What the check does not do

It does not judge the order of `connects_to`, of `requires`, or of Autoscale rules, nor image digests (`@sha256:`), `files`, or
`Secret` values. It is one cluster, one run of the check and one run of the control. Timings are not judged; the load average
is recorded at the start and the end of each run.
