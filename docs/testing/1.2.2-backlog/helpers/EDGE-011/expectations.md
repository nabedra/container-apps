# EDGE-011: expectations, written before the counted run

Record (frozen text): every resource name (app id, cron id, volume name, secret name, webhook name, connection name) is 1 to 63
characters of lower-case letters, digits and `-`, starting and ending with a letter or digit, so that `<app-id>.internal` is always a
valid DNS label. A 63-character app id succeeds; a 64-character name, an empty name, an upper-case letter, `_`, `.`, a space, a leading
or trailing `-` or a non-ASCII letter is refused with `invalid` and nothing changes. A name repeated within one request is refused with
`invalid`, never resolved by keeping the last. Pass: simulated cluster, 3 voters: for each kind a 63-character name is accepted; for
each kind, 64 characters, empty, `Web`, `a_b`, `a.b`, `a b`, `-a`, `a-` and a 2-byte UTF-8 letter are each refused `invalid` with every
list result unchanged; 5 duplicate-name documents are refused with nothing committed. Live cluster of 3 VMs: a 63-character app id;
`<app-id>.internal` resolves from a pod of another app. Negative control: a build that keeps the last of two duplicates fails.

An earlier reading of the task ("3 voters in sim; 63 and 64 character names per kind; 3 VMs live with a 63-character app id and an
`.internal` lookup from another pod; a keep-last mutant") agrees with the record.

## Reading (README table, `docs/api/v3.md`, `daemon/src/v3.rs`, `daemon/src/api/v2/batch.rs`; nothing else is read into the record)

| The record says | Read on 1.2.2 as |
|---|---|
| "simulated cluster, 3 voters", "in-process" | the live cluster of `live prepare` + `live enroll` (INPROCESS.md): controllers m1, m2, m4 (3 voters), worker m3 |
| "Live cluster of 3 VMs" | the same cluster: 3 controller machines and 1 worker (4 Docker machines, not 3); the record's cluster has no fixed worker count |
| app id | `id` of an `app` resource of `POST /v3/deploy` |
| cron id | `id` of a `job` resource (a manual job; `Cron` is `Job(schedule=...)`) |
| webhook name | `id` of a `webhook` resource (`name` is refused: "use id") |
| volume name | `name` of a volume in the `volumes` map of an app (the map key is the mount path), type `ephemeral` |
| secret name | `PUT /v3/secrets/{name}` (vehicle `secret`), and the `{"secret": name}` reference in the `env` of an app (vehicle `secret-ref`) |
| connection name | **no table row**: 1.2 has no connections collection, and a connection has no name; the nearest thing that carries a name is an entry of `connects_to` (the target app id, `app` or `app/udp`). Vehicle `connects-to`. A connection's own `name` field is not testable |
| `cluster.deploy(...)` | `Cluster.deploy(*resources)`, `POST /v3/deploy` |
| "invalid" | HTTP 400, `error.code` `invalid` |
| "every list result unchanged" | the API state and the stored state defined below, before and after |
| a "keep-last" build | `keep-last-duplicate.patch`: the three places that refuse a repeated name keep the last one instead (below) |
| "5 duplicate-name documents" | D1 two `app` resources with one id, D2 two `job` resources with one id, D3 two `webhook` resources with one id (the first two of a kind differ in content, so keeping the last is visible), D4 two volumes of one app with one name (mount paths `/a` and `/b`), D5 an app whose `connects_to` names one target twice |

Sentences about `usage.query`, `usage.costs`, prices or price sheets: the record has none. Registry hosts, route domains and metric names
are outside the record.

Not covered by any table, stated here: (a) the connection name (above); (b) whether an app and a job may share one id (names of different
kinds): the record says nothing, nothing is sent; (c) `PUT /v3/secrets/` for the empty secret name: the empty path segment may never reach the
validator, the expectation is the record's (`invalid`) and what is seen is reported as seen, the empty name is also sent in the reference
vehicle where it can reach the validator.

## Definitions fixed before the run

- **Vehicles** (7): `app`, `job`, `webhook`, `volume`, `secret`, `secret-ref`, `connects-to`. The valid and invalid forms of each are in
  `check.py` (`doc_for`); the id of the resource that carries the name (`e011vol`, `e011sr`, `e011ct`) is fixed and valid.
- **63-character names**: `e011<kind>-` followed by `0123456789abcdefghijklmnopqrstuvwxyz` repeated and cut at 63 (`n(tag, 63)`), starting
  with a letter, ending with a letter or digit, one `-` inside. The 64-character name is the same cut at 64.
- **The nine forms** (not the one of a name that is accepted): the 64-character name, the empty name, `Web`, `a_b`, `a.b`, `a b`, `-a`,
  `a-`, and `caf` + U+00E9 (a 2-byte UTF-8 letter). Each is sent for each vehicle: 7 x 9 = 63 refusals, each through one raw `POST /v3/deploy`
  (or `PUT`) on one controller, the controller of send number n being the n-th of (leader, follower, follower) rotating. No random choice
  exists, so there is no seed.
- **Accepted** (A1 to A3 per vehicle): the answer is 200; the resource is read back by its name (`GET /v3/apps/{id}`, `/v3/jobs/{id}`,
  `/v3/webhooks/{id}`, `/v3/secrets/{name}`, the app's declaration for the volume name and the `connects_to`), the name read back is
  63 characters long and equals the one sent; for the deploy vehicles the cluster revision rose by exactly 1.
- **Refused** (R1 to R5 per send): R1 the answer is not 2xx; R2 it is HTTP 400 with `error.code` `invalid`; R3 the API state is identical
  before and after, key by key; R4 the stored state of m1, m2 and m4 is identical, table by table (same exclusions as EDGE-012: `applied`,
  `idempotency`, `usage_*`, `shortage`, `machine_idle_episode`, the events `capacity.needed` and `machine.idle`, the counters
  `event_seq` and `shortage_seq`; the added rows of `idempotency` are reported per send); R5 no resource with the id of the carrier of
  the name exists afterwards (for the vehicles whose carrier id is fixed). The `path` and the message of each answer are recorded, not judged.
- **API state**: as in EDGE-012 (`status().revision`; every app with declaration, version, status, pods and sources, every job and run,
  webhook, secret name and version, volume, certificate id, token id, the price sheet, the machine scale, and the count and last cursor
  of `GET /v3/events` without `capacity.needed` and `machine.idle`). These are "every list result": `apps`, `jobs`, `webhooks`, `secrets`,
  `volumes`.
- **Series**: the first dump of a series is the first of two equal dumps 3 s apart; a send compares the dump before it with the one
  right after it; the dump after becomes the one before the next.
- **Duplicates** (D1 to D5): sent through raw `POST /v3/deploy` on a rotating controller; D1 also through `Cluster.deploy(App, App)` of the SDK
  on a follower (the SDK may refuse before it sends: what it did is recorded). Each is refused: R1, R2, R3, R4 as above, and R5 none of
  the ids of the document exists afterwards. The message and `path` are recorded. A twin of each (the document with one of the two
  copies) is sent afterwards on a rotating controller: 200, the revision rose by exactly 1, the resource exists with the content sent.
- **Why it is refused** (added after the first run, see the note): a duplicate document must be refused for the repeated name and not for
  another reason: the message or the `path` of the answer contains `duplicate resource` (D1 to D3), `already used by` (D4) or
  `connects_to[1]` (D5). D4 as sent in the first run carried `retain: false` on its ephemeral volumes, which the daemon refuses on its
  own; the document was corrected (the volumes as the SDK writes them) and D4 was run again alone (`rerun-d4`).
- **Live part** (L1 to L4): `e011app63` (the 63-character app id of the accepted case, now with `scale=1`, port 8080, `httpd`) and
  `e011q` (scale 1, port none, `connects_to` the 63-character app, command `sleep`) are deployed with one `cluster.deploy`; L1 both
  reach `ready` within 300 s; L2 `nslookup <63-char id>.internal` run in the container of the pod of `e011q` (through `docker exec` on its
  machine) exits 0 and answers exactly the addresses of the ready pods of the 63-character app (`apps.pods`); L3 the same for every pod of
  `e011q` (one); L4 the hostname of the pod's container is at most 63 characters (read, not judged). The querier declares
  `connects_to` because "a pod resolves `<app-id>.internal` to the ready pods of its own app and of the apps in its `connects_to`"
  (`docs/api/v3.md`; the row of COR-074).
- **Retry rule** (added after the first attempt, see the note): a write answered `503` or `504` (`unavailable`, `unknown_outcome`, for example
  on a leader change) is sent again with the same body and the same `Idempotency-Key` (`docs/api/v3.md` "Transport": "A write retry uses
  the same body and `Idempotency-Key`"), up to 3 sends; the answer that is judged is the last one, and the number of sends is in `sends.tsv`.
  No expectation changes: the answer judged must still be 200 (accepted) or 400 `invalid` (refused).
- **Load**: `uptime` at the start and at the end of each run. Nothing in the record is time-bounded; the load changes no result.
- **Control** (`keep-last-duplicate.patch`, built with `~/nca123/bin/mutant` from `2d68f36e` as `mut-EDGE-011`): in
  `daemon/src/api/v2/batch.rs` a repeated `(kind, id)` of a deploy removes the earlier resource instead of refusing; in
  `daemon/src/v2/validate/app.rs` a repeated volume name removes the earlier volume instead of refusing; in `daemon/src/v3.rs` a repeated
  `connects_to` entry is dropped instead of refused. The same `check.py` with `--control` on a new cluster. Expected: D1 to D5 are
  accepted (R1 to R5 and the twin expectations fail for them); everything else is unchanged.

## Pass for each sentence of the record (what is judged)

1. 3 voters: `status().voter_ids` has 3 members, a quorum, a leader.
2. For each of the 7 vehicles a 63-character name is accepted (A1 to A3): 7 of 7.
3. For each of the 7 vehicles each of the 9 forms is refused `invalid` with the state identical (R1 to R5): 63 of 63.
4. 5 duplicate documents refused `invalid` with nothing committed: 5 of 5 (and the SDK send of D1).
5. A 63-character app id on the live cluster is deployed with a pod ready (L1); `<id>.internal` resolves from a pod of another app (L2, L3).
6. The control accepts the duplicate documents (5 of 5 raw sends) and the check fails on them.

## Second and last attempt on `77423c0a` (written before the run)

Binary `~/nca123/rel/nca-77423c0a` (sha256 starts `6f7b6d29`, read at the start of each run), control built from `77423c0a` as
`mut-EDGE-011` (`keep-last-duplicate.patch` applies to it unchanged: `git apply --check` is clean). A new cluster for each run (prefix
`nca-bl-edge011`, subnet `172.31.235`, free at the start). The output goes to `evidence/assets/EDGE-011/rerun/{run,control}`.

Changes of the check, and the reason of each:

1. **No change to any expectation.** The empty secret name through `PUT /v3/secrets/` was expected `invalid` with the state unchanged
   in the first attempt, and is expected so now. Reason it can now hold: `daemon/src/api/v2/mod.rs` routes `GET`, `PUT` and `DELETE`
   `/v3/secrets/` to the handlers of a named secret (#460), whose name check refuses the empty name with `400 invalid`.
2. **D4 is sent in its corrected form from the start** (the volumes as the SDK writes them, no `retain`; `ec2dc1f8`). Reason: the
   first attempt found the fault of the harness; the check script already has the corrected form and the "refused for the repeated
   name" expectation (`WHY`).
3. **Kept** from the first attempt, unchanged: D5 built as a dictionary (the SDK refuses a repeated grant before it sends), and the
   resend of a write answered `503` or `504` with the same body and `Idempotency-Key` (see "Retry rule").
4. **Extra rows, reported apart from the 7 x 9 refusals and not counted in them** (prefix `X-` in `run.log` and `sends.tsv`). Each is
   expected `invalid` and the state unchanged. They were not in the first attempt.
   - `X-secret-empty-put`, `X-secret-empty-get`, `X-secret-empty-delete`: the empty secret name in the path (`PUT`, `GET`, `DELETE`
     `/v3/secrets/`), each sent once on each of the three controllers (leader m1, then the two followers, so that a request forwarded
     by a follower is among them): 9 sends. Expected for each: R1 not 2xx, R2 HTTP 400 and `error.code` `invalid`, R3 the API state
     identical, R4 the stored state of m1, m2 and m4 identical (the same definitions as for the 63 refusals). For `PUT` the body is
     `{"value": <made up>}`, for `GET` and `DELETE` none.
   - `X-sdk-secret-set`, `X-sdk-secret-get`, `X-sdk-secret-remove`: `cluster.secrets.set("", <made up>)`, `.get("")`, `.remove("")`
     through the SDK on the leader. Expected: each raises `ValidationError` (code `invalid`), state identical (API and stored). The SDK
     refuses a bad name before it sends (`sdk/python/src/nabedra_container_apps/_secrets.py` line 18, `_common.py` line 119), so no
     request reaches the daemon: that is what is recorded, and it is not read as a test of the daemon route.
   - `X-cli-secret-set`, `X-cli-secret-get`, `X-cli-secret-remove`: `nca secret set "" --value-stdin` (the made-up value on stdin),
     `nca secret get ""` and `nca secret remove ""` run on m1. Expected: a non-zero exit, the text `invalid` in the output, state
     identical (API and stored). The CLI refuses an empty name before it sends (`daemon/src/cli/mod.rs` lines 559 to 565 and 2811
     to 2814: `Error::invalid("empty secret name")`), so no request reaches the daemon either.
5. **Control**: the same `check.py --control` on the mutant built from `77423c0a`. Expected as before: D1 to D5 accepted (their R1
   to R5 and twin expectations fail); the nine extra rows are not touched by the patch and hold as on the product.

The pass reading for each sentence of the record is the list above ("Pass for each sentence"), with sentence 3 now expecting 63 of 63.
