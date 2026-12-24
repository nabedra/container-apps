# IDM-202 expectations (written before the counted run)

Record: "A lost write response produces exactly one effect". Product: `nca 1.2.2`, daemon source commit `77423c0a`, Python SDK of the same tree.

## Reading of the record (tables of README.md, and what no table covers)

- `apps.deploy` create and update, `cluster.deploy` of 3 apps: `cluster.deploy(App(...))` and `cluster.deploy(App, App, App)` (`POST /v3/deploy`). The table row "apps.deploy ... is cluster.deploy(...)" covers it. `apps.deploy` create is a deploy of an id that does not exist, update is a deploy of an existing id with another declaration.
- `apps.remove`, `apps.rollback`, `apps.restart`: `cluster.apps.remove(id)` (`DELETE /v3/apps/{id}`), `cluster.apps.rollback(id, revision)` (`POST /v3/apps/{id}:rollback`, `revision` is a history entry of the app), `cluster.apps.restart(id)` (`POST /v3/apps/{id}:restart`). No name changed.
- `crons.runs.trigger`: `cluster.jobs.run(job_id)` (`POST /v3/jobs/{id}/runs`) on a manual `Job` (README row `Cron`, `crons.runs`). The job requires a label no machine has, so its run stays `pending` and starts no container.
- `secrets.rotate`: the rotation action was removed in 1.2.2 (`docs/api/v3.md`, "secret rotation action have been removed"); README "Readings settled later" row SEC-022 reads it as a second `cluster.secrets.set(name, new value)` (`PUT /v3/secrets/{name}`). "One version for secrets.rotate" is read as: the secret's `version` goes from 1 to 2. Not covered by a table: that `secrets.set` is a repeatable write in the SDK (`write="repeatable"`) and the old `rotate` was non-repeatable. The SDK sends an `Idempotency-Key` for both classes, and this check does not depend on the class.
- "in-process 3-controller cluster, 5 seeds, `NCA_FULL=1`": run on the live cluster of 3 controllers (m1, m2, m4) and a worker (m3), as `INPROCESS.md` decides for this run. A seed fixes the order of the 24 (write kind, entry controller) cases, the client's per-attempt timeout of each case (2.0, 2.5, 3.0, 3.5 or 4.0 s) and a delay of 0 to 0.5 s before the write. `NCA_FULL=1` is `--seeds 5`; the script does not read it.
- "the daemon has no after-commit fault hook, and to the daemon a client that never reads the answer is a lost response": the client of each write is the SDK itself. A recording TLS proxy in front of the entry controller forwards the first request with the write's key to the daemon, reads the daemon's whole answer (the original response) and sends the client no byte of it. The SDK's per-attempt timeout passes, the client closes the connection without having read anything, and the SDK sends its own retry (same `Idempotency-Key`, same body) on a new connection. The proxy holds that retry until the harness has seen the commit in the state (reads of the entry controller's API), then forwards it. The daemon therefore never sees a client that hung up while the request was in flight: it sees a complete request and a complete answer written to the proxy. This reading is the harness's, not the record's.
- "Fake runtime start and stop counters" (record text for restart): the `create` events of Docker on the 4 machines for the app's containers, and the `pod.*` events of the cluster.
- "leader, 2 followers": the entry controllers are m1, m2, m4, and the leader at the start of the run is named in the note. The retry goes to the same entry controller as the first request (the proxy of that controller). "Through any controller" is read as the 3 entries; a retry through another controller than the first request is not part of the 120 runs.
- Left out for release 1.2.3: no sentence of this record is about `usage.query`, `usage.costs`, prices or price sheets. The answer of a job run has a `usage` field (null at creation); it is compared like any other field of the answer, because both answers hold the same stored value.

## The 120 runs

5 seeds (1 to 5), each 8 write kinds x 3 entry controllers = 24 runs, one after another on one cluster (a revision count needs no other write). Each run has its own app, job or secret id (`i2s<seed><kind><entry>`) and removes it afterwards.

| Kind | State before | The write | Effect measure |
|---|---|---|---|
| `deploy_create` | no app | `cluster.deploy(App(id, scale=0))` | cluster revision +1 |
| `deploy_update` | app at 1 revision | `cluster.deploy(App(id, env changed))` | cluster revision +1 |
| `cluster_deploy3` | none of 3 apps | `cluster.deploy(3 Apps)` | cluster revision +1 (one batch, one revision) |
| `remove` | app | `apps.remove(id)` | cluster revision +1, app gone |
| `rollback` | app at 2 revisions | `apps.rollback(id, first revision)` | cluster revision +1 |
| `restart` | app, scale 1, ready | `apps.restart(id)` | generation +1, one rollout |
| `secret_rotate` | secret at version 1 | `secrets.set(name, new value)` | version +1 |
| `trigger` | manual job, no run | `jobs.run(job)` | run count 0 -> 1 |

## Expectations of every run (named as in `cases.tsv`)

- pre: the 3 controllers show the same state (cluster revision, the run's apps with history and generation, secret version, runs of the job) before the write.
- R1: the SDK call returns a result, no exception.
- R2: exactly 2 requests with the key reach the proxy; the daemon answered the first with 200 or 201; the client received 0 bytes of that answer, closed the connection, and sent nothing more on it; the retry has the same method, target, key and body bytes (same SHA-256 fingerprint) and is answered 200 or 201; the client's close precedes the retry's arrival.
- R3: the harness reads the effect in the state of the entry controller (first read that satisfies the effect measure) at a time that is after the first request's arrival and not after the moment the retry was forwarded to the daemon.
- R4: the retry's body equals the original response (the first answer of the daemon, read by the proxy), compared as JSON apart from any `request_id` field. The byte comparison is recorded as an observation.
- R5: the identifiers in the SDK's result equal those of the original response: `Deployment` id, revision, action and changes (kind, resource and action of each change); for `remove` the (empty) changes; for `secret_rotate` the name and version; for `trigger` the run id and revision.
- R6: exactly one effect on each of the 3 controllers, read through each controller's API when the commit was seen (entry only), after the retry (1.5 s later) and settled (3.5 s after the retry; for `restart` when `GET /v3/deployments/{id}` of the answer says `ready`, then 2 s). The measure of the table above is exactly 1 against the state before the write, the original answer carries the revision (or version, or run id) that this implies (`revision` = revision before + 1; `secret` `version` = version before + 1; the run list is exactly the run of the answer; the history of each app has the new revision as newest entry and the expected length; rollback also generation +1; restart leaves the cluster revision unchanged; remove leaves no app), and the view after the retry and settled equals the view when the commit was seen.
- R7: the events of the run's apps (or job) after the write are the same list on the 3 controllers; for kinds other than `restart` the list after the retry and settled equals the list read when the commit was seen (the retry added no event); for `restart` there is exactly 1 `pod.draining` and 1 `pod.started` event of the app, and Docker's event streams of the 4 machines show exactly 2 `create` events for containers of the app (the first pod and the restart's).
- R8: each of the 3 controllers holds one receipt of the key in the `idempotency` table of its state database (read only), with a request hash equal to SHA-256 of METHOD, newline, path and query, newline, body of the request the proxy saw, and the 3 receipts carry the same response.
- Once: preflight (3 voters, quorum); the leader did not change from the first to the last request.

Whole run: 120 of 120 runs pass R1 to R8 and pre (9 expectations each, 1,080) plus the 2 single ones: 1,082 rows.

Not judged: timings, the retry's latency beyond the proxy's hold, the number of attempts beyond 2 (more than 2 fails R2).
Not tested (not in the record): a leader failover between the commit and the retry (IDM-006), the 24-hour window (RES-005), the plaintext scan of a stored result (SEC-032), a key reused with a different body (IDM-005), `usage`, prices and costs (release 1.2.3).

## Negative control

The same check against a daemon built from `ignore-key.patch` (the one line in `daemon/src/api/http.rs` where `idempotency_key` reads the header `idempotency-key` now reads a header nobody sends, so no write has a key), built with `~/nca123/bin/mutant` from commit `77423c0a`. Expected, as the record says: for `rollback` and `trigger` the retry is a second write, so R6 fails in all 15 runs of each kind with 2 effects (cluster revision +2 for `rollback`, 2 runs for `trigger`), and R4 (a second rollback or run answers with another id) fails. For the other kinds the record names nothing; whatever they show is reported as seen.

## Rerun

`bash docs/testing/1.2.2-backlog/helpers/IDM-202/run.sh` (about 30 minutes with the cluster), `CONTROL=1` for the control, which needs the mutant built by `~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/IDM-202/ignore-key.patch ~/nca123/rel/mut-IDM-202 77423c0a`.
