# PYCMP-002: expectations, written before the first counted run

Record: each API error code maps to one exception class (Python SDK, admin API v3). Reading table of the backlog applied:
`/v2` is `/v3`, `expected_revision` is `if_version` (`If-Match`), `runs.trigger` is `jobs.run`. Not covered by the table:
`secrets.rotate` (a non-repeatable write in the record) has no counterpart: v3.md says "the ... secret rotation action have
been removed" and the SDK has no such call. The record's sentence about it is left out; the three other non-repeatable
writes (`jobs.run`, `apps.restart`, `apps.rollback`; the only calls the SDK sends with `write="non_repeatable"`) are covered.

"Equal" means: `type(exc) is Expected` (exact class, a subclass does not count), `exc.code == code`, `exc.status == HTTP
status of the answer`, `exc.message == the answer's message`, `exc.request_id == the request id of the last answer the
server sent for that call` (read from the server's own log of the answer, never from the SDK).

## Scripted part (`check.py`)

Server: `helpers/shared/endpoint.py` (TLS, test CA, answers from a script, log of every request). Every answer carries a
fresh id `req_<tag>_<n>` in BOTH the `X-Request-Id` header and `error.request_id` of the body; the server logs each id with
the request it answered. A case is one call of the SDK against a route with a tag in its path, query or body that picks its
script. Statuses are those of v2.md section 5: invalid 400, unauthenticated 401, forbidden 403, not_found 404, conflict 409,
unavailable 503, unknown_outcome 504.

10 routes (the SDK call that makes them; write class as the SDK sends it):

| # | Route | Call | Class |
|---|---|---|---|
| R1 | `POST /v3/jobs/{id}/runs` | `jobs.run` | non-repeatable write |
| R2 | `POST /v3/apps/{id}:restart` | `apps.restart` | non-repeatable write |
| R3 | `POST /v3/apps/{id}:rollback` | `apps.rollback` | non-repeatable write |
| R4 | `POST /v3/apps/{id}:start` | `apps.start` | repeatable write |
| R5 | `PUT /v3/secrets/{name}` | `secrets.set` | repeatable write |
| R6 | `DELETE /v3/apps/{id}` | `apps.remove` | repeatable write |
| R7 | `POST /v3/deploy` | `cluster.deploy` | repeatable write |
| R8 | `GET /v3/apps/{id}` | `apps.get` | read |
| R9 | `GET /v3/apps` | `apps.list` (paginated) | read |
| R10 | `POST /v3/usage:costs` | `usage.costs` | read (a POST) |

Methods covered: GET, POST, PUT, DELETE.

**S1 (gates the record, 70 answers).** 7 codes on R1..R10. Expected class by code:
`invalid` ValidationError, `unauthenticated` AuthenticationError, `forbidden` ForbiddenError, `not_found` NotFoundError,
`conflict` ConflictError, `unavailable` UnavailableError (also on the three non-repeatable routes: the daemon says the write
was never proposed), `unknown_outcome` UnknownOutcomeError on R1..R3 and TransportError on R4..R10 (the answer is 504 on
every attempt, so the retries end on it). For the 63 answers that are not unknown_outcome-on-a-read/repeatable write:
class, `code`, `status`, `message` and `request_id` equal as defined above. For the 7 answers of unknown_outcome on R4..R10:
class equal; `code`, `status`, `message`, `request_id` are reported, not gated (the exception is the SDK's own).
S1a: on every route the 7 codes give 7 distinct classes. S1b: over the 70 rows every class is observed with one code only
and every code with one class per kind of route (UnknownOutcomeError on writes that are non-repeatable, TransportError
otherwise); the id of every answer of the run is distinct from every other.

**S2 (gates, 20 answers).** An unknown code `teapot` (status 418, valid error JSON) on R1..R10 and a non-JSON 502 body
(`<html>Bad Gateway</html>`, `text/html`) on R1..R10: `type(exc) is ContainerAppsError` and `exc.status` equals the HTTP
status (418, 502). `exc.code` and `exc.request_id` are reported (for the 502 the body has no id, so the header's id is the
expected value, reported, not gated).

**S3 (stream opening, gates, 21 answers).** The 7 codes as the answer that opens a stream: `apps.logs`, `jobs.runs.logs`,
`cluster.watch` (the error is raised on the first `next()`). Expected as S1: stream opening is a read, so unknown_outcome
gives TransportError. Class, `code`, `status`, `message`, `request_id` equal for the 18 answers that are not unknown_outcome,
class only for the 3 that are.

**S4 (beyond the record, reported, not gating).**
- S4a: `internal` 500 on R1..R10 gives exactly ContainerAppsError with status 500 (gated like S2: the record says an
  unknown code; `internal` is a wire code the SDK has no class for).
- S4b: a 200 stream whose second line is `{"error": {...}}` for each of the 7 codes, on `apps.logs`: the class by code
  (gate: class and `code`), `status` and `request_id` reported (unknown_outcome in a stream: reported, no expectation).
- S4c: an error body without `request_id` in the body: `exc.request_id` equals the `X-Request-Id` header (gate); an error
  body whose `request_id` differs from the header: which one the exception carries is reported (no expectation).
- S4d: a 503 whose body is not the error JSON (HTML) on R8 and R1: ContainerAppsError itself, status 503, one request
  (gate); count of requests reported.

The number of requests per case is logged and reported (PYFT-004 owns the retry rules, not gated here).

**Negative control** (SDK copy, `errors.py`: `"unavailable": UnavailableError` replaced by `"unavailable": TransportError`).
Expected on the same `check.py`: it exits non-zero; the failing rows are exactly the `unavailable` rows of S1 (10), of S3
(3) and of S4b (1), the distinctness rows S1a of R4..R10 (7: there unavailable and unknown_outcome both end on TransportError;
on R1..R3 unknown_outcome is UnknownOutcomeError, so S1a holds) and the row S1b "every class is seen with one code only";
no other row fails. The control is also expected to stop retrying `unavailable` (one request per case instead of five): reported.

## Live part (`live_check.py`)

Cluster of 3 controllers (m1, m2, m4) and a worker (m3), binary `nca-2b0f1eaa`. The SDK client is attached to m2 through a
recording proxy on the host (TLS terminating, forwards each request with its headers to m2:7400 and returns the daemon's
answer unchanged; it logs every answer's status, `X-Request-Id` header and body). The SDK's key is a copy of the real key
whose CA is the proxy's; the proxy forwards the real key. The same request, replayed from the proxy's log with `curl` straight
to m2:7400 (key from a header file, never printed), is the reference.

For each case: the SDK raises exactly the expected class; `exc.code` and `exc.status` equal the `code` and the status of the
curl answer; `exc.request_id` equals both the header and the body id of the answer the proxy logged for that call (those two
equal each other); `exc.message` equals the proxy-logged message. Extra, reported: whether the id appears in the journals of
the three controllers; curl's own header id equals its body id and differs from the SDK's id.

| Case | Provocation | Expected |
|---|---|---|
| L1a | `apps.get` with a key that was issued and then revoked before the client's first call; the SDK's first request, the handshake `GET /v3/info`, is the answer | AuthenticationError, `unauthenticated`, 401 |
| L1b | `apps.get` by a client that had succeeded with the key, after the key was revoked: the answer is that of `GET /v3/apps/{id}` | AuthenticationError, `unauthenticated`, 401 |
| L2 | `apps.restart` with a read-scope key | ForbiddenError, `forbidden`, 403 |
| L3 | `apps.get` of an app that does not exist | NotFoundError, `not_found`, 404 |
| L4 | `apps.remove(app, if_version=<older cluster revision>)` of an existing app | ConflictError, `conflict`, 409 |
| L5 | `cluster.deploy(App(image=<registry>/live/<repository>:<tag that the registry does not have>))` (a value only the server can reject) | ValidationError, `invalid`, 400 |
| L6 | m1 and m4 stopped (`systemctl stop nca`), client attached to m2: `apps.start`, then `apps.restart` | UnavailableError, `unavailable`, 503 |

L7 (beyond the record's six): `apps.logs` of an app that does not exist, the error that opens a stream: NotFoundError,
`not_found`, 404, the same checks.

L6 also sends `apps.get` (a read): reported (the class must follow curl's answer). After L6 the stopped daemons are started
again. L1..L5 run with all three controllers up. Nothing of L1..L6 changes state (deploy of L5 is refused before commit;
the stale remove is refused).

Live control: the same `live_check.py` with the SDK copy of the negative control. Expected: L1..L5 pass; L6 fails because the
SDK raises TransportError instead of UnavailableError.

Expectation for the whole record: scripted S1..S3 all rows true, live L1..L6 all true, control as above. A failed part is
rerun once only for a fault of the harness, and the note says so.
