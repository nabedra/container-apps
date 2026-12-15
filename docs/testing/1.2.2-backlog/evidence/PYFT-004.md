# PYFT-004: writes are resent only when safe

Python SDK 1.2.2 (admin API v3), `sdk/python/src` at commit `aa4c8a70bbe86ba23f3e4457ff995449d5d8923b` of branch `bl/PYFT-004` (helpers and this note committed on top; no product file changed). sha256 over the relative names and bytes of all `*.py` of `sdk/python/src/nabedra_container_apps`: `b5d23a0006060545312509ed4b9899a9067f77a9f1ad0f8ab25767c2a12a3543`. Python 3.14.4, OpenSSL 3.5.5, WSL Ubuntu. Scripted endpoint: `helpers/shared/endpoint.py` (test CA, per-request script, log of every request; the `GET /v3/info` handshake is left out of every count below).

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYFT-004/run.sh` (about 2 minutes: the check on the real SDK, then on a patched copy). Logs: `assets/PYFT-004/run.log`, `cases.tsv` (90 rows: scenario, requests, gaps between them, class raised, status), `control/`.

Reading table: `crons.runs.trigger` is read as `jobs.run(job_id)` (`POST /v3/jobs/{id}/runs`); the table says `crons.runs` becomes `jobs.runs`, but `jobs.runs` is the collection of existing runs and the trigger is `jobs.run`. `secrets.rotate` (named by PYFT-011) does not exist in 1.2.2. Expectations are from PYFT-004 and, for the class raised, PYFT-011 (observed, not judged). The 5-attempt limit and the backoff numbers (0.5 s, 1 s, 2 s, 4 s plus 0-20 %) are not in the record; the check asserts only "2 to 5 requests", gaps of at least 0.4 s that do not shrink, and reports the measured values.

## The six writes

| Method | Wire | Class (v2.md section 6.2, the SDK passes `write=`) |
|---|---|---|
| `cluster.deploy(App)` | `POST /v3/deploy`, batch body | repeatable |
| `apps.stop(id)` | `POST /v3/apps/{id}:stop`, empty body | repeatable |
| `secrets.set(name, value)` | `PUT /v3/secrets/{name}` | repeatable |
| `apps.remove(id)` | `DELETE /v3/apps/{id}` | repeatable |
| `jobs.run(id)` | `POST /v3/jobs/{id}/runs` | non-repeatable (creates a run each time) |
| `apps.restart(id)` | `POST /v3/apps/{id}:restart` | non-repeatable (new generation each time) |

Plus one read, `cluster.status()`, and, for two writes, a refused connection.

## Observations (real package: `PASS: 0 failures`, exit 0)

1. Never resent after a definitive answer: for each of the 6 writes and each of the 6 outcomes (`invalid` 400, `unauthenticated` 401, `forbidden` 403, `not_found` 404, `conflict` 409, `incompatible_api` 410), the script answered the error once and then a success. Exactly 1 request was logged in all 36 cases, no success was ever reached, and an exception was raised (`ValidationError`, `AuthenticationError`, `ForbiddenError`, `NotFoundError`, `ConflictError`, and `UnavailableError` for `incompatible_api` with status None).
2. Never resent after a success: a `200` answer logged exactly 1 request on 6 of 6 writes, no exception.
3. Never resent after a local `ValidationError`: an invalid argument (`deploy()` with nothing, `stop("Bad Id")`, `set(name, 5)`, `remove(..., disconnect="yes")`, `run("")`, `restart("")`) raised `ValidationError` with 0 requests logged (not even the handshake) on 6 of 6.
4. Closed connection on every attempt (the request is read completely, then the connection is dropped): 5 requests on 6 of 6 writes (within 2 to 5). `unknown_outcome` (504) on every attempt: 5 of 5 on 6 of 6. `unavailable` (503) on every attempt: 5 of 5 on 6 of 6. A refused connection on every attempt (`secrets.set`, `jobs.run`, counted as `socket.connect` events to the dead port): 5 and 5. The same on a read (`cluster.status`): 5, 5, 5, and 1 request after a `409` (then success scripted).
5. Backoff, over the 21 exhausted rows: 4 gaps per call, by position 0.50-0.60 s, 1.04-1.20 s, 2.02-2.44 s, 4.01-4.79 s; none shrinks.
6. The resend carries the same request: in every exhausted row all requests are identical in method, target, body and `Idempotency-Key`. In the 18 rows "failure, then 200" (closed, 504, 503, on 6 writes) the call made 2 requests and returned the success; a second call on the same client then made 1 request with a different `Idempotency-Key` (18 of 18), so the caller's later call is a new write with a new key.
7. Exceptions at the end (PYFT-011 class, observed, not judged; the check reports a mismatch as its own line, there was none): all-503 raised `UnavailableError` (status 503) for all 6 writes and the read; closed and all-504 raised `TransportError` on the 4 repeatable writes and the read, and `UnknownOutcomeError` on `jobs.run` and `apps.restart` (status 504 in the all-504 row); refused raised `TransportError` on `secrets.set` and `jobs.run`.

## Negative control

`run.sh` copies `sdk/python/src` and, in `_transport.py::_call`, makes a `409` answer continue the attempt loop like a `503` instead of raising (diff at the top of `assets/PYFT-004/control/run.log`; tree sha256 `45e17f635dc50b400dbc5c5d89ce04ffe5523b62095cf54f4461b748614786bb`). The same `check.py` on it exited 1 with 13 failures, all of them the intended ones: for each of the 6 writes `FAIL <method>/conflict: 2 requests logged, expected exactly 1 (exception -)` and `... no exception: the scripted success after the refusal was reached`, and `FAIL cluster.status/conflict: 2 requests, exception -` for the read. No other row failed on the mutant.

## Not observed, and limits

- The first run of the check had a fault of its own in the two refused-connection rows (the client reused its idle connection to the stopped endpoint, so nothing was refused: 0 attempts); the rows were fixed to make the warm-up answers close the connection and the whole `run.sh` was run again. The evidence is from that second run; the first run's other 86 rows gave the same counts.
- "The caller gets the exception PYFT-011 assigns" was checked for the classes named above only on this scripted endpoint; the live-cluster sentences of PYFT-011 are not part of this record.
- No 5-minute budget, jitter bound or per-attempt timeout was exercised: every row ended by the attempt count. `tokens.create`, `machines.*`, `volumes.*` and `apps.metrics_push` were not run; `apps.rollback` and the other writes of the repeatable class were not run either.
- That resending a non-repeatable write is safe rests on the daemon deduplicating by `Idempotency-Key`; this record observes only that the SDK sends the same key. The daemon was not involved.

## Tension between the record and the documents (reported, not resolved)

- PYFT-004 says a write is resent after the connection closed before an answer and after `unavailable` or `unknown_outcome`, without distinguishing classes. v2.md section 6.2 says the same for every write, non-repeatable ones included ("Every retry reuses the same key and body"), and the SDK does it: `jobs.run` and `apps.restart` made 5 requests each on closed and on 504. But the docstrings of `apps.restart`/`apps.rollback` and v3.md line 9 say that an exhausted ambiguous write can have committed and the caller must check (run history, `apps.status().generation`) before starting another run. Both statements hold in the observed behaviour (resend under one key inside a call, a new call is a new write), but "resent only when safe" is true for a non-repeatable write only if the daemon's receipt (v2.md section 6.1, 24 hours) is honored on every path, and v2.md says writes without a key are not deduplicated and that a metrics push keeps no receipt (its key is ignored, a repeat is applied again), which PYFT-004 does not mention.
- v2.md's error table maps `410 incompatible_api` to `UnavailableError`, the same class as the retried `503 unavailable`. The SDK decides by status, not class (observed: 1 request for 410, 5 for 503), so the two are not distinguishable by exception class; PYFT-004 lists `incompatible_api` among the never-resent outcomes and PYFT-011 assigns it no class.
