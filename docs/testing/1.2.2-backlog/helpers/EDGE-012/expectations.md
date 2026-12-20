# EDGE-012: expectations, written before the counted run

Record (frozen text): a deployment is refused with `invalid`, naming the referring field and the missing name, and commits nothing
when a reference does not resolve against the declaration plus the committed state it would leave: a `Secret` in the env of an app,
a cron or a handler that names a secret that is not set (the whole `cluster.deploy(*apps)` call is refused); a `shared` volume while
no volume handler exists; a `Connection` source or target that names a missing app; a cron `app_id` that names a missing app. An image
is not a reference: a registry login is chosen by matching the image's host, and an image whose host matches no login is resolved
anonymously, as public images are. Pass: simulated cluster, 3 voters; a corpus of at least 12 documents covering the 7 kinds (the
three secret kinds also inside a 3-app batch and through `nca app deploy -f`), through the SDK calls and the admin API; each answer
`invalid`, its message containing the missing name; the cluster revision, every list result and the event count unchanged; each
case's twin with the reference resolved succeeds. Negative control: a build without the secret check accepts an app whose
environment names a missing secret, whose pods then fail to start, and fails.

## Reading (README table, `docs/api/v3.md`, `plans/1.2.0/networking-and-storage.md`; nothing else is read into the record)

| The record says | Read on 1.2.2 as |
|---|---|
| "simulated cluster, 3 voters", "in-process" | the live cluster of `live prepare` + `live enroll` (INPROCESS.md): controllers m1, m2, m4 (3 voters), worker m3 |
| `cluster.deploy(*apps)`, the SDK calls | `Cluster.deploy(*resources)`, `POST /v3/deploy` |
| `nca app deploy -f` | `nca deploy -f FILE` (`-` reads standard input), `POST /v3/deploy` |
| `Secret` in `PodSpec.env` of an app / a cron / a handler | `env={"K": Secret(n)}` of an `App` / a scheduled `Job` (`schedule=`) / an event `Job` (`on=`) |
| a `shared` volume while no volume handler exists | `Volume(type="shared")` mounted by an `App` while no `Job` with `infrastructure=True` handles the five `volume.*` events |
| a `Connection` target that names a missing app | an entry of `connects_to` of an app that names an app not declared |
| a `Connection` source that names a missing app | **not expressible**: the source of a grant is the workload that declares `connects_to`, which is in the document itself. Facts only (D19): kind `connection` and a `source` field are refused as unknown, `/v3/connections` is 404 |
| a cron `app_id` that names a missing app | `connects_to` of a scheduled `Job` (a job has no `app_id`; the reading of PYCOR-037 and EDGE-204), also tried with an event job and a manual job (extras) |
| "a registry login is chosen by matching the image's host" | `PrivateImage(ref, credentials=Login(...))` carries its login with the image; a plain string image is pulled anonymously |
| "the cluster revision, every list result and the event count" | `status().revision`; the API state below; events counted over `GET /v3/events` without the two background types |
| "invalid" | HTTP 400, `error.code` `invalid`; SDK `ValidationError` (status 400); CLI `error: invalid: ...`, exit 1 |

Sentences about `usage.query`, `usage.costs`, prices or price sheets: the record has none. (The price sheet and the usage rows are only
read as part of the state that must not change.)

## Definitions fixed before the run

- **Document**: the list of resources of one `Cluster.deploy` call. The corpus is `corpus.py` (21 documents, 7 kinds, see the table of
  `evidence/EDGE-012.md`); the documents as sent are `corpus.json`.
- **Refusal checks**, for each send of a document that names a missing reference (R1 to R7):
  R1 not accepted (SDK raises, raw answer is not 200, CLI exit is not 0); R2 code `invalid` (SDK `ValidationError` 400, raw 400 `invalid`,
  CLI exit 1 with `error: invalid:`); R3 the message contains the missing name (one of the case's `names`); R4 the referring field is named:
  for the SDK and the raw API the answer's `path` equals the case's path (`resources[i].env["K"]`, `resources[i].connects_to`, ...; for the
  shared volume the path or the message contains `volumes`), for the CLI the message contains the path; R5 the API state is identical
  before and after, key by key; R6 the stored state of m1, m2 and m4 is identical before and after, table by table; R7 no resource of
  the document exists afterwards (for the batch documents none of the three, so the whole call was refused).
- **API state** (R5): `status().revision`; every app (declaration, version, status, pods, sources), job (declaration, version, paused,
  incarnation), run, webhook, secret (name and version), volume, certificate id, token id, the price sheet and the machine scale, and the
  event count and last cursor over `GET /v3/events` without `capacity.needed` and `machine.idle` (the leader's capacity task emits them
  by itself).
- **Stored state** (R6): every table of `/var/lib/nca/state.db` of m1, m2, m4 by hash and row count, except `applied`, `usage_*`,
  `shortage`, `machine_idle_episode`, `idempotency` (the stored answer of a write with an `Idempotency-Key`, reported per refusal as
  `idempotency_rows_added`), the events `capacity.needed` and `machine.idle` of `event` and the counters `event_seq` and `shortage_seq` of
  `state_meta`. The same exclusions and the same dry runs as EDGE-204.
- **Series**: the first dump is the first of two equal dumps 3 s apart (`settled`); a refusal compares the dump before it with the one
  right after it, the dump after becomes the one before the next; a twin starts a new series with a settled dump.
- **Sends**: each document through the SDK on each of the 3 controllers (leader first), through the raw admin API on one controller
  (rotating: leader, then the two followers), and, for the 7 secret documents marked `cli`, through `nca deploy -f -` on each of the 3
  controllers. D01 is also sent as a preview (`dry_run`). There is no random choice, so there is no seed: the rotation is the index of
  the document modulo 3.
- **Twin**: the document after the steps that resolve the reference (set the secret, deploy the target app, deploy the volume handler),
  sent once through a transport that rotates SDK, raw and CLI (CLI only for the documents marked `cli`). T1 it is accepted; T2 the
  cluster revision rises by exactly 1 from the value read after the resolution step; T3 every resource of the document exists
  and its declaration names the reference; T4 for the scale-1 app the app is `ready` within 180 s; T5 after every twin no committed
  declaration of the API names a missing secret or app (`dangling_api`), and at the end the stored declarations of m1, m2 and m4 are
  equal and name none (`dangling_stored`).
- **Image sentence** (I1, I2): I1 a plain string image on the registry host of a login that another app declares (`d20a`) is accepted
  (revision +1, no request for a login); I2 an image on a host that does not exist is refused with `503 unavailable` (the registry is
  unreachable), the message does not contain `login`, `credential` or `secret`, and nothing is committed (R5, R6, R7).
  Not observable here: that the resolution carries no `Authorization` header.
- **Control** (`--control`, daemon `mut-EDGE-012`, patch `skip-secret-check.patch`: the existence test of a secret never fires for
  an app, a scheduled job or an event job): the same check. Expected: the documents D01 to D11 and D20 are accepted, so R1, R2 and
  the state checks fail for them; and C1: the accepted `d02a` (scale 1) has no ready pod when it is read for up to 60 s, no
  pod is `running` or `ready`, and a pod is `failed` or carries a message (read from `apps.pods` and `apps.status`).

## What decides each sentence

| Sentence | Observed true when |
|---|---|
| E1 3 voters | `status().voter_ids` has 3 entries, `quorum_available`, a leader named, 4 machines active |
| E2 corpus of at least 12 documents covering the 7 kinds | the corpus has at least 12 documents (21), and each of the 7 kinds has a document or a stated reason: secret-app D01 to D07, secret-cron D08 and D09, secret-handler D10 and D11, shared volume D12 (and D12b), connection target D13 to D15, cron app D16 (and D17, D18); connection source has none (not expressible, D19 gives the facts). D06, D17, D18, D12b, D20 and D21 are extras of mine: places of 1.2.2 that hold a reference, counted and reported apart |
| E3 each answer `invalid` | R2 holds for every send of every document (per kind) |
| E4 message contains the missing name | R3 holds for every send |
| E5 names the referring field | R4 holds for every send |
| E6 revision, lists, events unchanged | R5 and R6 hold for every send |
| E7 whole batch refused | R7 holds for D03, D04, D05, D09, D11 |
| E8 twin succeeds | T1 to T5 hold for every case |
| E9 image is not a reference | I1 and I2 hold |
| E10 control | the control fails R1/R2/R5 for the secret documents and C1 holds |

An expectation is never loosened after the run. A sentence the product fails is reported as it is, with the file and line.
