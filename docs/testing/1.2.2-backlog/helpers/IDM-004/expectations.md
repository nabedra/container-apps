# IDM-004 expectations (fixed before the first run)

Record (frozen): "For every write (`PUT`, `POST`, `DELETE`) on the admin API, a request that repeats an earlier request's
`Idempotency-Key`, token, method, path and body, which is what the SDK's transparent retry sends, is answered with the stored
response of the first: the same HTTP status and JSON body, including a stored error such as `conflict`. It commits no further
change: no revision, generation, allocation, cron run or event. [...] This holds for any number of repeats and when one proposal
reaches the replicated log twice, because the key is checked where the entry is applied. Keys and their stored results are
retained for 24 hours [...]."

PASS: "Simulated cluster, 3 voters, 30 seeds: for 14 write calls (`apps.deploy`, `cluster.deploy`, `apps.rollback`, `apps.remove`,
`apps.restart`, `apps.stop`, `connections.deploy`, `crons.deploy`, `crons.runs.trigger`, `secrets.set`, `secrets.rotate`,
`registries.set`, `machines.label`, `tokens.revoke`) send each with a fresh key, then 3 repeats; answers equal the first apart
from `request_id`; list results and event count stay unchanged; each cron run gets one container start. Negative control:
removing the key check fails."

An earlier reading of the record asked for "3 voters x 30 seeds x 14 write calls x 3 repeats", a duplicated log entry hook and a
key-check-off mutant. The record's PASS text has the first and the last; it has no hook (the duplicated proposal is a sentence of
the SPEC, "when one proposal reaches the replicated log twice", not of the PASS). Nothing here can make a leader propose an entry
twice, so that sentence is not tested and is named as not observed.

## Reading (names only; no number changes)

| The record says | Read as | Source |
|---|---|---|
| simulated cluster, 3 voters, fake runtime | the live Docker cluster `m1`, `m2`, `m4` (controllers, voters) and worker `m3`, real Docker on every machine | `INPROCESS.md` of this run |
| `apps.deploy` | `cluster.deploy(App(...))`: `POST /v3/deploy`, one `app` resource, a new app with `scale=0` | README reading table |
| `cluster.deploy` | `cluster.deploy(App(...), Job(...))`: two resources in one `POST /v3/deploy` | table |
| `crons.deploy` | `cluster.deploy(Job(..., schedule="0 0 1 1 *"))` | table (`Cron` is `Job(schedule=...)`) |
| `connections.deploy` | `cluster.deploy(App(..., connects_to=[other app]))` | table (`Connection(a, b)` is `connects_to`) |
| `crons.runs.trigger` | `cluster.jobs.run(job_id)`: `POST /v3/jobs/{id}/runs` on a manual `Job` | table |
| `secrets.rotate` | `cluster.secrets.set(name, new value)` on a secret that exists: `PUT /v3/secrets/{name}` | table, "Readings settled later" (SEC-022): "A rotation is a second `set` with a new value" |
| `secrets.set` | `cluster.secrets.set(name, value)` of a new name | |
| `apps.rollback`, `apps.restart`, `apps.stop`, `apps.remove`, `machines.label`, `tokens.revoke` | same names on 1.2.2: `POST /v3/apps/{id}:rollback` (body `{"revision": 1}`), `:restart`, `:stop`, `DELETE /v3/apps/{id}`, `POST /v3/machines/{id}:label`, `DELETE /v3/tokens/{id}` | `docs/api/v3.md` |
| `registries.set` | removed by 1.2.2 with nothing in its place (README, COR-061, PYFT-011): left out, so 13 of the 14 calls are tested | |
| cron run "container start" | a `start` event of Docker on one of the 4 machines for the container of the run (`nca-_crons-<job>.<run>-1-g1`) | `INPROCESS.md` ("fake runtime start counters are read from Docker's event stream") |
| "answers equal the first apart from `request_id`" | same HTTP status, and the JSON body equal after every key `request_id` (at any depth) is removed. Whether the bytes are equal is recorded too (v2.md section 6.1 says byte-identical) | v2.md 6.1 |
| "list results and event count" | see Snapshot below | |
| allocation | pods of the seed's apps and the containers of all four machines (names and start times) | no table maps it |
| 30 seeds | `random.Random(seed)`, seeds 1 to 30 | |
| `usage.query`, `usage.costs`, prices, price sheets | no sentence of the record is about them. The `usage` field of a run is left out of every comparison (the machine fills it in after a run ends; release 1.2.3 replaces it) | brief |

"Send each with a fresh key": the SDK is used to make each request (its `Transport._head` is wrapped in this process to stop at the
moment the SDK has built the write, so nothing is sent by it and no product file changes); the method, target, body bytes and `If-Match`
that the SDK built are sent raw with a key of this check (`sha256(tag:seed:call)` first 32 hex characters, so no key is reused
between runs; the tag is random per run and is written to the raw data) and the SDK's header names. The three repeats are the same
bytes, key and token, each through a controller drawn by the seed.

## Seeds

A seed `S` (1..30) is `random.Random(S)`. It fixes: the order of the calls of the seed; for each call the controller of the first
request (rotating through `m1`, `m2`, `m4` so that over the 30 seeds each call starts 10 times on each controller) and the controller
of each of the 3 repeats (drawn); the value of a secret and of a label. Every seed runs alone (the cluster revision and the event list are
global). The leader is read at the start and at the end of each seed.

## Per seed

Setup (not judged), made once for all 30 seeds before the first seed, in batches of 10 seeds per `POST /v3/deploy`, then settled: app `dNN-rb`
(`scale=1`, busybox `httpd` on 8080, two revisions: `V=1` then `V=2`; the rollback goes to the older one), app `dNN-rs` (`scale=1`), apps `dNN-st` and
`dNN-rm` (`scale=0`), manual job `dNN-jr` (`echo ok`), secret `dNN-sr` (value 1), a `read` API key (for `tokens.revoke`). (A first try with a
`sleep` command never became ready, because the readiness check waits for port 8080; the harness was changed to `httpd` before any counted run.)
At the start of a seed the cluster is settled again; at its end the seed's resources are removed. Then the 15 cases below in the seed's order: the 13 calls (`dNN-d1`, `dNN-d2`/`dNN-d2j`, `dNN-cj`, `dNN-cn`
are new ids), and two extra cases that are not among the 14 (stored errors):

1. `apps.deploy` (new app `dNN-d1`), 2. `cluster.deploy` (new app `dNN-d2` and manual job `dNN-d2j`), 3. `crons.deploy` (new job `dNN-cj`, schedule
   `0 0 1 1 *`), 4. `connections.deploy` (new app `dNN-cn` with `connects_to=[dNN-st]`), 5. `apps.rollback(dNN-rb, 1)`, 6. `apps.restart(dNN-rs)`,
   7. `apps.stop(dNN-st)`, 8. `apps.remove(dNN-rm)`, 9. `crons.runs.trigger` = `jobs.run(dNN-jr)`, 10. `secrets.set(dNN-sk, value)`,
   11. `secrets.rotate` = `secrets.set(dNN-sr, new value)`, 12. `machines.label(m3, {dNN: value})`, 13. `tokens.revoke(read key)`.
   Extra X1: `apps.stop(dNN-absent)` (answer `404 not_found`); extra X2: `apps.rollback(dNN-rb, 1, if_version=<stale>)` (answer `409 conflict`).

For each case: S0 = the state settled before it (the S2 of the case before); the first request; settle; S1; repeat 1, 2, 3 (each followed
by a short read); settle; S2.

Snapshot (read through each of the 3 controllers): cluster status (`revision`, `app_count`, `machine_count`); the lists `apps`, `jobs`,
`runs` (field `usage` removed), `secrets`, `tokens`, `machines` (id, address, role, ingress, labels, state, daemon_version; the heartbeat and
resources change by themselves); the ids of every event after the seed's base cursor; for each app of the seed that exists, `status`
(revision, generation, stopped, state, pod counts, message) and `history`.

Settled: the three controllers agree on `revision` and the last event id; every app of the seed is `ready` for its `scale` or `stopped`
(or `scale=0`); every run is `succeeded`, `failed` or `cancelled`; and the tuple (revision, event ids, app statuses, run states) was equal
for 2.5 s (async cases: restart, rollback, run, remove, stop) or 0.6 s (the others), at most 90 s.

Expectations, per case (15 per seed, 450 cases over the 30 seeds):

- A. Precondition: the first answer is 2xx (cases 1 to 13) or the named error (X1, X2); and S0 differs from S1 in what the call does:
  new id in `apps`/`jobs` (1 to 4), a new revision in `history` of `dNN-rb` and `status.revision` up (5), `status.generation` up (6), `stopped` true (7),
  the app absent (8), one new run of `dNN-jr` (9), a secret `dNN-sk` with version 1 (10), `dNN-sr` with version 2 (11), the label on `m3` (12), the
  token absent from `tokens` or listed as no longer valid (13); nothing for X1 and X2 (S0 equals S1).
- B. Three repeats: each answers the first's HTTP status, and the first's JSON body after removing every `request_id` (3 of 3). Bytes recorded.
- C. After each repeat: cluster `revision`, the last event id and the `status` of the touched app equal S1's (3 of 3).
- D. S2 equals S1 as JSON on each of the 3 controllers (lists, revision, app statuses with their `generation`, histories, event ids), and the three
  controllers equal each other in S2.
- E. Case 9 only: the job has exactly 1 run in S2 and exactly 1 Docker `start` event with the run's container name over the 4 machines (read for the
  window from the first request to the end of the case); each answer of the 4 has the same run id. Over the seed: the starts of all containers named
  `nca-_crons-dNN-*` equal the number of runs of the seed's jobs (`dNN-jr`, `dNN-d2j` and `dNN-cj` get no run, so 1).
- G. Cases 5 and 6: Docker `start` events of containers named for the app (`dNN-rb-`, `dNN-rs-`) on the 4 machines: at least 1 between the start of the
  case and the end of S1 (G0: the counter sees the rollout), and the same number at the end of S2 (G: the repeats start no container). Over the window
  from 2 s before the case.
- F. Case 11: the three repeats return the version of the first answer, and S2 has version 2 (one version committed). Case 6: `generation` of S2 equals S1's
  (one rollout). Case 5: `history` has one new id. Case 8 and 13: the three repeats return 200 and not `not_found` (covered by B).

A case passes when A to F hold. The seed passes when its 15 cases pass. The whole run passes when 30 of 30 seeds pass.

## Negative control

A daemon whose key check is removed. `ignore-key.patch` changes the one line of `idempotency_key` in `daemon/src/api/http.rs` that reads the header,
`headers.get("idempotency-key")` becomes `headers.get("x-ignored-idempotency-key")`, so no write carries a key (what is checked at the front
doors, `daemon/src/api/v2/deploy.rs` `receipt()`, and where the entry is applied, `daemon/src/state/apply.rs` "RetryAppliesOnce", is not reached).
This is the same mutant as IDM-203's. Build: `~/nca123/bin/mutant ... 77423c0a`. The same check (all 30 seeds) on a fresh cluster of the mutant.

Expected, written before the run (the check should fail where a repeat is a new write):
- fails B/D/E/F: `crons.runs.trigger` (4 runs, 4 starts, 4 distinct run ids), `apps.restart` (generation +3, four different deployment ids), `apps.rollback`
  (new revisions), `apps.remove` (the repeat answers `not_found` or `removed: false`), `tokens.revoke` (the repeat answers `not_found`), and the 4 deploys
  (the repeat answers `action: unchanged` against `created`);
- may still hold, because the write is naturally idempotent without a key: `apps.stop`, `machines.label`, `secrets.set`, `secrets.rotate` (same value), X1 (a
  repeated 404). They do not tell the daemons apart and are reported as they come out.

The check on the product exits 0 only when 30 of 30 seeds pass; on the mutant it must exit 1.

## Not tested

- "When one proposal reaches the replicated log twice": nothing can make the leader propose an entry twice; not tested.
- "Retained for 24 hours by the leader-stamped time": no clock is changed; the 24 hours are not observed (the repeats come within a minute of the first).
- `registries.set` (removed in 1.2.2). A key reused with another request or another token (IDM-005's). Different keys sent twice.
- Anything about `usage.query`, `usage.costs`, prices or price sheets.
