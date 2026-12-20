# PYCMP-002: each API error code maps to one exception class

Python SDK 1.2.2, admin API v3. The SDK is `sdk/python/src` of branch `bl/PYCMP-002`, based on `origin/backlog/1.2.2` at `c405ce67`; its `*.py` files under `nabedra_container_apps` have the sha256 `4d8bd14c424f222ae17c952cf9cde8288887714f75cf5fda17bb9692755b7632` (relative names and bytes, in order), and `git diff 2b0f1eaa HEAD -- sdk daemon/src` is empty, so the SDK and the daemon source are those of `2b0f1eaa`. The daemon is the release binary `~/nca123/rel/nca-2b0f1eaa`, sha256 starts `98e439d5fe407ab1`, version 1.2.2, API 3 (`assets/PYCMP-002/cluster-version.txt`). The expectations (`helpers/PYCMP-002/expectations.md`), the check and the run script were committed at `77ef7b38` before the counted run, and the counted run used exactly those files.

Tools: Python 3.14.4 for the scripted part, Python 3.11.18 for the live part, OpenSSL 3.5.5, curl 8.18.0. The scripted part is the scripted HTTPS endpoint of `helpers/shared/endpoint.py` (test CA, answers from a script, log of every request). The live part is a cluster of 3 controllers (m1 leader, m2, m4) and a worker (m3), prefix `nca-bl-pycmp002`, subnet `172.31.251`, on the binary above.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYCMP-002/run.sh` (about 10 minutes plus one minute for the cluster; add `SKIP_UP=1` for a cluster that is already up). Assets in `assets/PYCMP-002/`: `check.log`, `table.tsv` (one row per case: wire code and status, expected and observed class, code, status, message, request id, id of the last answer, request count), `mapping.tsv`, `answers.tsv` (every answer the server sent, with the id in the header and in the body), `requests.tsv`, `live.log`, `live_table.tsv`, `run.log`, `cluster-status.txt`, `cluster-version.txt`; `control/` has the same for the control and `mutation.diff`.

## Readings

The reading table of the backlog applies: `/v2` is `/v3`, `expected_revision` is `if_version`, `runs.trigger` is `jobs.run`. One part of the record has no counterpart and is left out: `secrets.rotate`, a non-repeatable write in the record. v3.md says the secret rotation action has been removed and the SDK has no such call. The SDK sends three calls as non-repeatable writes (`write="non_repeatable"`: `jobs.run`, `apps.restart`, `apps.rollback`); they are covered. The record's `expected_revision` case is read as the app's own version: in v3 "Conditional operations use the fetched resource's own version" (`status.py`), and the daemon answers `409 conflict` "stale app version" to `If-Match` with a lower version.

"Equal" was fixed before the run: `type(exc) is Expected` (the exact class), `exc.code` equals the answer's code, `exc.status` the HTTP status, `exc.message` the answer's message, and `exc.request_id` the id of the last answer the server sent for that call, read from the server's own log of the answer.

## Scripted part

The server answers each case from a script chosen by a tag in the request. Every answer carries a fresh id in the `X-Request-Id` header and in the body's `error.request_id` (the same value), and the server logs the id with the request it answered. 238 answers were sent in the run and all 238 ids are distinct (`answers.tsv`). 10 routes: `jobs.run`, `apps.restart`, `apps.rollback` (non-repeatable writes), `apps.start`, `secrets.set` (PUT), `apps.remove` (DELETE), `cluster.deploy` (repeatable writes), `apps.get`, `apps.list` (paginated), `usage.costs` (a POST that reads). The run took 34 s with 8 cases in parallel; load average 9.30 at the start and 7.47 at the end.

- **The 7 codes on 10 routes (70 answers): observed true.** The classes were as stated on all 70: `invalid` ValidationError, `unauthenticated` AuthenticationError, `forbidden` ForbiddenError, `not_found` NotFoundError, `conflict` ConflictError, `unavailable` UnavailableError (also on the three non-repeatable writes), `unknown_outcome` UnknownOutcomeError on the three non-repeatable writes and TransportError on the other seven routes. For the 63 answers that are not `unknown_outcome` on a read or repeatable write, `code`, `status` (400, 401, 403, 404, 409, 503), `message` and `request_id` equal those of the answer, and the `request_id` is that of the last answer: for `unavailable`, which the SDK retried, each of the 10 cases got 5 answers with ids `req_<tag>_1` to `_5` and the exception carries `_5`. For the 7 `unknown_outcome` answers on reads and repeatable writes the class is TransportError (code `transport`, no status, id of the last 504); those fields are reported, not gated (`table.tsv`).

  Mapping table (observed class, `mapping.tsv`):

  | code (status) | jobs.run | apps.restart | apps.rollback | the other 7 routes |
  |---|---|---|---|---|
  | invalid (400) | ValidationError | ValidationError | ValidationError | ValidationError |
  | unauthenticated (401) | AuthenticationError | AuthenticationError | AuthenticationError | AuthenticationError |
  | forbidden (403) | ForbiddenError | ForbiddenError | ForbiddenError | ForbiddenError |
  | not_found (404) | NotFoundError | NotFoundError | NotFoundError | NotFoundError |
  | conflict (409) | ConflictError | ConflictError | ConflictError | ConflictError |
  | unavailable (503) | UnavailableError | UnavailableError | UnavailableError | UnavailableError |
  | unknown_outcome (504) | UnknownOutcomeError | UnknownOutcomeError | UnknownOutcomeError | TransportError |

- **7 codes give 7 distinct classes: observed true** on every one of the 10 routes (10 rows `S1a` in `check.log`). Every class is observed with one code only (TransportError with `unknown_outcome`, UnknownOutcomeError with `unknown_outcome`), and every code gives one class per kind of route.
- **An unknown code and a non-JSON 502 body (20 answers): observed true.** Code `teapot` with status 418 and the body `<html>Bad Gateway</html>` (`text/html`) with status 502, each on the 10 routes: `type(exc) is ContainerAppsError` and `status` 418 or 502 on all 20. The unknown code is carried as `teapot`; the 502 gets the code `http_502`; the 502's `request_id` is the header's id.
- **Streams (21 answers): observed true.** The 7 codes as the answer that opens `apps.logs`, `jobs.runs.logs` and `cluster.watch` (the watch raises on the first `next()`): the same classes as for reads, `unavailable` after 5 requests, `unknown_outcome` TransportError after 5 requests.
- **Beyond the record (reported, 23 more cases, all as expected):** `internal` (500) on the 10 routes is exactly ContainerAppsError with status 500; a 503 with an HTML body on `apps.get` and `jobs.run` is exactly ContainerAppsError with status 503 after one request (not retried); an error body without `request_id` gives the header's id; an error line `{"error": ...}` inside a 200 stream of `apps.logs` raises the class of its code (ValidationError ... UnavailableError) with `status` None.
- **Observations without an expectation:** an `unknown_outcome` error line inside a stream raises UnknownOutcomeError (`errors.py:170-178`, `_transport.py:841,886` call `_wire_error(None, ...)` without retries), where the record gives TransportError for a read whose retries end on `unknown_outcome`; a mid-stream line has no retries, and the daemon is not known to send it, so this is reported as a difference, not as a failure. When the body's `request_id` differs from the header's, the exception carries the body's (`error_from_wire`, `errors.py:187-217`).
- **Requests per case:** 50 of the 70 answers of S1 are definitive and were sent once; the 20 `unavailable` and `unknown_outcome` cases were sent 5 times each (retry rules are PYFT-004).

## Live part

Client on the host attached to m2 (`172.31.251.12:7400`) through a recording proxy: it terminates TLS with a test CA, forwards each request with its headers and the real key to m2, returns the daemon's answer byte for byte and logs each answer's status, `X-Request-Id` header and body `request_id`. The SDK's key is a copy of the real key whose CA is the proxy's. The reference is `curl` straight to m2: the request is replayed from the proxy's log (method, path, query, headers, body) with the key in a header file that is deleted at once; curl's answer gives the code and status. No key was printed or written to an asset. Load average at the start of the live product run 6.47 15.11 13.33, at its end 10.17 12.83 12.79 (`live.log`).

| Case | Provocation | SDK raised | `code`, `status` | curl | request id |
|---|---|---|---|---|---|
| L1a | `apps.get` with a key issued and revoked before the first call; the answer is the handshake `GET /v3/info` | AuthenticationError | `unauthenticated`, 401 | 401 `unauthenticated` | exception = header id = body id of the logged answer |
| L1b | `apps.get` after the key was revoked in the middle of a session; answer of `GET /v3/apps/{id}` | AuthenticationError | `unauthenticated`, 401 | 401 `unauthenticated` | same |
| L2 | `apps.restart` with a read key | ForbiddenError | `forbidden`, 403 | 403 `forbidden` | same |
| L3 | `apps.get` of a missing app | NotFoundError | `not_found`, 404 | 404 `not_found` | same |
| L4 | `apps.remove(app, if_version=<version - 1>)` | ConflictError | `conflict`, 409 | 409 `conflict` | same |
| L5 | `cluster.deploy` of an image tag the registry does not have | ValidationError | `invalid`, 400 | 400 `invalid` | same |
| L7 (extra) | `apps.logs` of a missing app | NotFoundError | `not_found`, 404 | 404 `not_found` | same |
| L6a | `apps.start` with m1 and m4 stopped (`systemctl stop nca`), attached to m2 | UnavailableError | `unavailable`, 503 | 503 `unavailable` | same, the 6th answer of 6 (handshake and 5 attempts) |
| L6b | `apps.restart` (non-repeatable) in the same state | UnavailableError | `unavailable`, 503 | 503 `unavailable` | same, 6th of 6 |
| L6c (reported) | `apps.get` (read) in the same state | UnavailableError | `unavailable`, 503 | 503 `unavailable` | same |

- **The class matches: observed true** on L1a, L1b, L2, L3, L4, L5, L6a, L6b (and L7, L6c).
- **`code` and `status` equal those of the same request sent with curl: observed true** on all 10 (`live_table.tsv`: exception code and status, curl code and status).
- **The exception's `request_id` equals the id of that very answer: observed true** on all 10. In each case the id in the exception equals both the `X-Request-Id` header and the body's `request_id` of the last answer the proxy logged; for L6a, L6b and L6c, where the SDK made 5 attempts, the 5 answers have 5 distinct ids and the exception carries the last. The exception's message equals the answer's message in all 10. curl's own answer carries one id in header and body (equal to each other) that differs from the SDK's, so each request has its own id. The daemons' journals name only 1 of the 40 ids (the forbidden answer of L2); they are not a witness for the rest.
- **The other sentences about 2 of 3 controllers:** the daemon on m2 reported `quorum_available` false before the cases; each unavailable answer took about 10 s from the daemon (`t_resp - t_req` of `live_table.tsv`: 10.0 s) and its message is "no leader", so the call took 58 s. Afterwards both daemons were started, the cluster settled (4 machines active, 3 voters, a leader, quorum), the cluster revision was unchanged (10 before, 10 after), the app was unchanged and the deploy refused in L5 had committed nothing (`pycmp2-bad` does not exist).

## Negative control

The control is a copy of the SDK (`cp -rL`, never the tree) whose `errors.py` line 176 `"unavailable": UnavailableError` is replaced by `"unavailable": TransportError` (`control/mutation.diff`). `git status` of `sdk`, `daemon` and `aws-handler` is empty after the run (end of `run.log`).

- Scripted: `check.py --control` exited 1 with 22 failing rows, and the failing set equals the set written before the run: the `unavailable` rows of S1 (10 routes, each "class TransportError != UnavailableError"), of S3 (3 streams) and of S4b (1), the distinctness rows S1a of the 7 routes where `unavailable` and `unknown_outcome` both end on TransportError (R4 to R10), and the row "every class is seen with one code only". "Failing and not expected: []; expected and not failing: []" (`control/check.log`). All other rows (S1 other codes, S2, S4a, S4c, S4d) still pass. The 13 `unavailable` cases of S1 and S3 were sent once instead of 5 times, as predicted.
- Live: the same `live_check.py` with the copy: L1a, L1b, L2, L3, L4, L5 and L7 pass; L6a and L6b fail with "raised TransportError: no leader instead of UnavailableError", and so does the reported read L6c (class TransportError for curl's code `unavailable`). The script exited 1 (`control/live.log`).

## Reruns and harness faults

The counted run is one full run of `run.sh` (product scripted, control scripted, product live, control live) and was not repeated. Before it, the harness was tried on subsets without counting: the scripted groups S2, S4a to S4d and S3 once each (no failure), and the live part without the outage three times. The first of those hung because the recording proxy had not been started (harness fault); the second showed that a revoked key is answered at the handshake `GET /v3/info`, which led to the two cases L1a and L1b and to taking the last answer including the handshake; the third passed. These trial runs raised the fixture app's version in the cluster before the counted run (the check reads the version it needs), and the expectations of L1a, L1b and L7 were written into `expectations.md` before the counted run. No expectation was loosened.

## Not covered

- `secrets.rotate` (removed in v3, see Readings).
- The live half provokes the 6 codes the record names; a real `unknown_outcome` (504) answer of the daemon was not provoked, so that code is observed only on the scripted endpoint.
- HTTP statuses other than the documented ones for the 7 codes were tried only with the codes `teapot` (418), `internal` (500) and the non-JSON 502 and 503 bodies, not with the 7 codes on other statuses.
- The scripted part does not exercise every public call, only the 10 routes and 3 stream opens named above. The route table of PYCOR-016 has the full list of calls.
- Streams broken after they started, retries and the class chosen when no answer arrives are PYFT-004 and PYFT-011, `incompatible_api` is PYCMP-001 and the expired cursor PYFT-010 (outside this record).

## Product defects

None found. One difference is reported above: an `unknown_outcome` error line inside a stream raises UnknownOutcomeError (`_transport.py:841` and `:886`), not TransportError.

## Verdict

PASS. On the scripted endpoint each of the 7 codes on 10 routes (70 answers) raised the class the record states, with the answer's `code`, `message`, `request_id` and status, and the 7 codes gave 7 distinct classes on every route. An unknown code and a non-JSON 502 raised `ContainerAppsError` itself on all 10 routes, and the 7 codes at the opening of three streams mapped as for reads. On the live cluster the 6 codes were provoked as the record says: the class matched, `code` and status equalled those of the same request sent with `curl`, and the exception's `request_id` equalled the header and the body field of the very answer the SDK received. The control that maps `unavailable` to `TransportError` fails 22 rows, the set written down beforehand, and the live `unavailable` case.

Reading: `runs.trigger` is `jobs.run`, `secrets.rotate` no longer exists and is left out, and the stale `expected_revision` is a stale `if_version` of the app.

Not observed: a real `unknown_outcome` from the daemon. One difference that no sentence judges: an `unknown_outcome` line inside a 200 stream raises `UnknownOutcomeError` with no status.
