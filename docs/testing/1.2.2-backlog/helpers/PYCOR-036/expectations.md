# PYCOR-036 expectations (written before the first run)

Record: "Image tags are pinned at deploy and move only on refresh" (Python SDK, admin API v3). Product: daemon binary
`~/nca123/rel/nca-99c364ed` (sha256 starts `92e7d313`; the daemon sources of this clone are identical to `99c364ed`), Python SDK of
branch `bl/PYCOR-036`. Check: `check.py` (scripted part and live part), control: `mutate.py`, both started by `run.sh`. Live fixture:
prefix `nca-bl-pycor036`, subnet `172.31.246`, 3 controllers (m1, m2, m4) and 1 worker (m3), registry of the fixture at
`172.31.246.29:5000`. This file is committed before the first run and is not edited after it.

## Reading of the record (README table, plus what it lacks)

- `apps.deploy` is `cluster.deploy(App(...))` (table). `PodSpec.image` is the flat `image`. `status().revision` is
  `cluster.status().revision` (the cluster revision; `apps.status(id).revision` is read as well).
- `refresh_images=True` is the field of the batch body (`POST /v3/deploy`), `refresh_images` of `cluster.deploy` (PYCOR-010 reading).
- Not in the table, so named here. `images.resolve(image)` was removed in 1.2 on purpose: `docs/api/v3.md` ("The separate connections
  collection, image resolution call, ... have been removed"). So these sentences have nothing to apply to and are not judged:
  (a) "`images.resolve(image)` sends no write and returns the digest-pinned reference string for the tag as it is at that moment",
  (b) the PASS sentence "`images.resolve` returns the D3 reference at that moment", (c) "from ... `images.resolve` for 4 image forms"
  in the scripted part. What is shown for them: introspection that the call is gone (X1) and a replacement that gives the same
  information, the **preview**: `cluster.deploy(App(...), dry_run=True, refresh_images=True)` returns `Preview.resolved_images`, a map
  workload -> {image string -> pinned reference}, and a preview commits nothing (v3.md "Deploy": "A preview returns `changes`,
  `resolved_images` by workload and an opaque `review_token`"; "A preview already contacts the registry"). The replacement is
  tested at the moment the record tests `images.resolve`: after D3 is pushed (and after the rollback), see C1 to C4. Its equal
  of "sends no write" is: the daemon commits nothing (no change of cluster revision, app revision, generation, history, pods,
  containers, events). Whether the SDK itself classes the preview request as a write is recorded, not judged (cluster.py: every
  `POST /v3/deploy` is `write="repeatable"`, so it carries an `Idempotency-Key`).
- "the path of the image": through `POST /v3/deploy` the daemon prefixes the item, v3.md "Validation errors": `resources[i].image`
  (`resources[0].image` for one app passed alone, `resources[1].image` for the second item of a batch). The record's
  `pod_spec.image` / `apps[i].pod_spec.image` are the 1.1 spelling of the same place.
- "unreachable registry": v3.md "Validation errors" (last row of the image table): "The registry or ECR cannot be reached:
  `503 unavailable`, before anything is committed", with no path; the daemon code (`api/v2/deploy.rs`, `image_error`) maps only
  `not_found` and registry refusals to `invalid` at the image. The record says `invalid` for all three. Both are written down:
  E3 (contract) and E3r (the record's words). The record's sentence is judged by E3r and will be reported as it comes out.
  The SDK retries a `503` (5 attempts within 5 minutes, one `Idempotency-Key`; `_transport.py` module text), so "the call is not
  retried" holds for `invalid` and is expected not to hold for `unavailable`.
- A silent registry (no answer) can block a deploy for over two minutes (known); the unreachable registry used here refuses the
  connection at once: `172.31.246.29:5999`, a closed port on the fixture registry's host.
- "4 image forms" is not defined in the record. Fixed here: F1 `nginx`, F2 `nginx:1.27`, F3 `registry.example.com:5000/team/app:v1`,
  F4 `ghcr.io/acme/web@sha256:<64 hex>`; the 1.2.2 form `PrivateImage(ref, credentials=Login(...))` is a fifth, beyond the record.
- D1, D2, D3: three images `FROM busybox:stable` plus one layer `RUN echo <marker> > /marker`, so they differ in content and digest.
  `Dk` (the digest) is the `Docker-Content-Digest` the registry answers for the tag right after the push (HEAD with the manifest,
  OCI index and list accept types); the `digest:` of `docker push` is read as well and must equal it.
- "what really runs": the inner Docker of the machine that runs the pod. For each running container named `nca-<app>-...`:
  `docker inspect {{.Image}}` is the image id; P = that image's `RepoDigests` (`docker image inspect <id>` on the same machine)
  contain `REPO@Dk`, and `docker exec <container> cat /marker` prints marker k. Q = the image id equals the config digest of the
  manifest of `Dk` (read from the registry; expected on the classic overlay2 store of the machines). P and the marker are judged;
  Q is judged too and printed.

## Scripted part (`helpers/shared/endpoint.py`, no cluster)

X1 (introspection, no network). A name that contains `resolved` is the replacement's own field (`Preview.resolved_images`, `Revision.resolved_images`) and is not
counted as a `resolve`. Judged: (a) `dir(cluster)` has no public name containing `image` or `resolve`; (b) no object a
`Cluster` exposes as a collection (every public attribute that is not a method) has a public name containing `image` or `resolve`;
(c) the package namespace `nabedra_container_apps` and its submodules have no public name containing `resolve`; (d) no code
string constant (outside docstrings) in the package names `/v3/images` or `images:resolve`. Printed, not judged: every docstring
or comment line of `sdk/python/src` that still names `images.resolve` or `images:resolve`, and the number of public methods walked.

X2 (the three refusals' shape, scripted `400 invalid` with path and request id): for each of the 5 forms F1..F4 and the
`PrivateImage` form, and for each of the 3 calls: (1) `cluster.deploy(App)`, (2) the preview `cluster.deploy(App, dry_run=True)`,
(3) `cluster.deploy(Job, App)` with the bad image on the second item, the endpoint answers `400 invalid` with path
`resources[0].image` (`resources[1].image` for call 3) and request id `req_x2_<n>`: the exception has exact class
`ValidationError` (`type(e) is ValidationError`), `e.path` equal to the answer's, `e.request_id` equal, `e.status` 400, `e.code`
`invalid`; the endpoint logged exactly 1 `POST /v3/deploy` (and nothing else except the one `GET /v3/info` of a new client); the
`image` string of the logged body item equals the one given (byte for byte; for `PrivateImage` the `ref` equals it); the body
`refresh_images` is `false`; `dry_run` is `true` for call 2 and `false` for calls 1 and 3. That is 4 forms x 3 calls = 12 exact
cases of the record, plus 3 of `PrivateImage`.

X3 (class from the answer): for the 3 calls with form F2, an answer `404 not_found` gives exact `NotFoundError` and an answer
`401 unauthenticated` gives exact `AuthenticationError`, each after exactly 1 `POST /v3/deploy`; `e.path` and `e.request_id` are the
answer's.

X4 (the flag): `cluster.deploy(App)` sends `"refresh_images": false` and `cluster.deploy(App, refresh_images=True)` sends `true`
(1 request each). A scripted preview answer `{"changes": [], "resolved_images": {"app/a": {"nginx:1.27": "nginx@sha256:<hex>"}},
"review_token": "t"}` is read by `Preview.resolved_images` as the same map.

## Live part (`check.py`, run tag `pn`; ids and the repository carry the tag)

L0: 3 voters, quorum available, 4 machines.

Images: repository `REPO = 172.31.246.29:5000/live/pin-<tag>`, tag `stable`. D1, D2, D3 are pushed in turn through the registry's
published loopback port. `d1 != d2 != d3` and the registry's `Docker-Content-Digest` equals the `digest:` of `docker push` each time.

App `pn-app`: `App(image=REPO:stable, command=["httpd","-f","-p","8080","-h","/"], reserved_cpu=0.05, reserved_memory="16Mi",
stop_timeout="1s", scale=2)`, deployed through `cluster.deploy` of an SDK client at a recording proxy in front of m1 (the proxy logs
method, path, `Idempotency-Key`, status and request id of every request, and from a deploy body the images and flags).
"Snapshot" = cluster revision, app revision, generation, history ids, pod ids with generations, and container ids and names
(`nca-pn-app-`) on all four machines (`docker ps -a --no-trunc`).

1. Deploy with D1 the tag's content: `created`; ready within 3 minutes; each of the 2 pods has `Pod.image == REPO@d1`; `apps.history`
   newest `resolved_images` is `{REPO:stable: REPO@d1}`; the 2 running containers satisfy P(d1) and marker 1 (and Q).
2. Push D2 under `stable`. Identical redeploy (a new equal `App`), sent through m1 (proxy), m2 and m4 in turn: 3 of 3 `unchanged`,
   `changes == []`, `Deployment.revision` unchanged, snapshot equal to the one before (same pod ids, same container ids), `Pod.image`
   still `@d1`, containers still P(d1) and marker 1, no `pod.scheduled`/`app.*` event after it, and exactly 1 `POST /v3/deploy` per call
   with `refresh_images` false.
3. `refresh_images=True`: `updated`, `changes` not empty, revision before + 1, generation before + 1, ready within 3 minutes; after it
   2 pods of the new generation, all `Pod.image == REPO@d2`; within 60 s exactly 2 running containers, each P(d2) with marker 2 (and Q);
   `history` newest `resolved_images` `{REPO:stable: REPO@d2}`; the body had `refresh_images` true.
4. `refresh_images=True` again (the tag still at D2): `unchanged`, snapshot equal to the one after 3, no event.
5. Push D3. Identical redeploy without refresh: `unchanged`, snapshot equal, `Pod.image` still `@d2` (beyond the record: the tag moved
   again and nothing changed).
6. `apps.rollback(pn-app, <revision id of the first deploy>)`: revision before + 1, ready within 3 minutes; 2 pods, `Pod.image ==
   REPO@d1`; 2 running containers P(d1) with marker 1 (and Q) although the tag is at D3; `history` newest `resolved_images` is
   `{REPO:stable: REPO@d1}`; the first revision's `resolved_images` is `REPO@d1`.
7. The replacement of `images.resolve`, after D3 (the tag is at D3, the app runs D1). Snapshot S0 before:
   C1 preview of `App(pn-app, image=REPO:stable, ...same fields)` with `dry_run=True, refresh_images=True`: `Preview.resolved_images` holds
   exactly one pin and it is `REPO@d3`;
   C2 preview of the same declaration under a new id `pn-probe` with `dry_run=True` (no refresh; nothing stored for the id): its pin is `REPO@d3`;
   C3 preview of the same app without refresh: printed, not judged (expected: the stored pin `REPO@d1`);
   C4 no write: after the 3 previews the snapshot equals S0, the cluster revision is unchanged, no app `pn-probe` exists, no event of
   `app.*` or `pod.*` after the cursor taken before; the proxy shows for each preview exactly 1 `POST /v3/deploy` with `dry_run` true
   (`refresh_images` true for C1 and false for C2 and C3) and no request but `GET`s for the reads. Printed: whether the request
   carried an `Idempotency-Key`.
   Also (X1d): raw `POST /v3/images:resolve` through the transport raises `NotFoundError` (404 `not_found`).
8. The three refusals, each as call 1 (`cluster.deploy(App)`, new id) and call 3 (batch of a valid new app, then the bad one), through
   the proxy, with the cluster revision read before and after:
   - E1 missing tag: `REPO:no-such-tag` (the repository exists, the tag does not). Exact `ValidationError`, `code` `invalid`, status 400,
     `path` `resources[0].image` (call 1) / `resources[1].image` (call 3), the message names the image string, `request_id` non-empty and equal to
     the `request_id` of the daemon's answer seen at the proxy (the `X-Request-Id` header is printed), cluster revision unchanged, neither app
     exists afterwards, exactly 1 `POST /v3/deploy` (not retried).
   - E2 private image without a login: `172.31.246.28:5000/priv/app:1`, a registry of mine (htpasswd, TLS with its own CA installed
     in the machines' Docker) that answers 401 to anonymous requests; the image exists there. Same expectations as E1; the message says
     that the registry refused access.
   - E3 unreachable registry (contract): `172.31.246.29:5999/live/none:1`. Exact `UnavailableError`, `code` `unavailable`, status 503,
     `path` None, `request_id` non-empty and equal to the last answer's, cluster revision unchanged, no app, 5 `POST /v3/deploy`
     with one `Idempotency-Key`; the time is printed with the load average.
   - E3r (the record's words): the exception of E3 is `ValidationError` carrying the image path and the request id, after 1 request.
   - E2c (beyond the record, setup control): after `cluster.secrets.set("pn-regpw", ...)`, a preview of
     `PrivateImage(172.31.246.28:5000/priv/app:1, credentials=Login(username=..., password=Secret("pn-regpw")))` succeeds and
     its pin is `PRIVREPO@<digest of that image>`, so the refusal of E2 is the missing login.
9. At the end every app of the tag is removed and the secret removed.

## Negative control (`mutate.py`)

A copy of the SDK (`cp -rL`, patched copy only) whose `Cluster.deploy` always sends `"refresh_images": true`. The same `check.py` on the
same cluster (tag `ct`) must fail the unchanged-redeploy case: step 2 (`unchanged` expected, `updated` seen) and, as the consequence,
what follows. The scripted X4 (flag) fails too. `git diff` of the clone afterwards is empty for `sdk` and `daemon`.

## What is not covered (known before the run)

Only one mutable tag on the fixture registry (HTTP, no manifest list of several platforms); Docker Hub tags; a silent registry;
`PrivateImage` with `aws_iam`; jobs (the record speaks of apps); the daemon's behaviour with two controllers racing to resolve.
