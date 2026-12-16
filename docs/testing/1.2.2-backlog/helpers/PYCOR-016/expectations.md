# PYCOR-016: expectations, written before anything ran

Record: "Each method makes one call to its route". Python SDK 1.2.2, admin API v3. This file and `routes.py` (the
method-to-route table) were written from `docs/api/v3.md`, `docs/api/v2.md` (the rows v3.md keeps: "For secrets, webhook
deliveries, prices, events, cluster status and metrics, usage, backup and machine-local routes retain the previous
methods under `/v3`"), `docs/testing/1.2.2-backlog/README.md` and the signatures of
`helpers/PYCOR-012/expected.txt`. At the time of writing nothing of what the SDK sends had been read: the SDK source was
not opened, and no request of it had been looked at. They are committed before the first run of `check.py`.

## How the record is read on 1.2.2

- `/v2` is `/v3`; `docs/api/v2.md` is `docs/api/v3.md` and the v2.md rows that v3.md keeps (table above).
- `PUT /v2/apps/{app_id}` for `apps.deploy` is `POST /v3/deploy` for `cluster.deploy(...)` (README table: the deploys of the
  collections are gone). `DELETE /v2/apps/{app_id}` for `apps.remove` is `DELETE /v3/apps/{id}`, with `?disconnect=true`
  when `disconnect=True`.
- `crons`, `crons.runs`, `runs.trigger` are `jobs`, `jobs.runs`, `jobs.run` (`POST /v3/jobs/{id}/runs`); `crons.runs.wait`
  and `crons.runs.logs` are `jobs.runs.wait` and `jobs.runs.logs`.
- The collections of a `Cluster` are `apps`, `machines`, `secrets`, `volumes`, `jobs` (and `jobs.runs`), `tokens`, `usage`,
  `prices`, `webhooks`, `certificates` and `machine_scale`. `connections`, `registries`, `images` and `crons` are gone.
- Mappings the README tables lack, fixed here before the run: (1) `webhooks.get/remove/test/deliveries` take the webhook
  `id` (PYCOR-012 row), a DNS label as every declaration id (v2.md section 1 "IDs": "webhook names"); (2) the volume
  methods of 1.2 are `list`, `get`, `remove`, `done`, `failed` with the routes of v3.md ("Physical volumes", "Retained
  disposal", "Operation response"); (3) the route of `volumes.done(request_id)` and `volumes.failed(request_id, message)`
  is `POST /v3/volumes/{request_id}:done` and `:failed`; (4) `machines.drain_status(id)` is `GET /v3/machines/{id}/drain`
  (v3.md "Machine inventory"); (5) `machines.label` is `POST /v3/machines/{id}:label`, `webhooks.remove` is
  `DELETE /v3/webhooks/{id}`, `webhooks.test` is `POST /v3/webhooks/{id}:test`, `prices.remove` is `DELETE /v3/prices`
  (the command line table of v3.md); (6) `apps.metrics_push` is `POST /v3/apps/{id}/metrics` (v2.md 11.2, kept);
  (7) `cluster.metrics`, `cluster.resources`, `cluster.status`, `cluster.watch` are `GET /v3/cluster/metrics`,
  `/v3/cluster/resources`, `/v3/cluster/status`, `/v3/events` (v2.md 11.1, kept).

## The exceptions of the record, and what today's documents add (named before the run)

The record's own list: lists that page (PYCOR-013), `Deployment.wait_ready`, `jobs.runs.wait`, `machines.drain` (which
waits), the streams `apps.logs`, `jobs.runs.logs`, `watch`, and the two-step issue of `tokens.create` and
`machines.invite` (PYCOR-032). Today's documents add these, and no others:

1. **The handshake.** `GET /v3/info` is the first network operation of a `Cluster`, once, and its result is cached for the
   life of the client (v2.md section 2, "Versioning and handshake"; v3.md "Transport": "Check `GET /v3/info` ... before using
   a context"). So the first call of a client logs 2 requests, the handshake then the call; every later call of the same
   client logs exactly 1. A new TLS connection does not add a request (v2.md: "only via the `X-NCA-Cluster-Id` response
   header").
2. **Retries.** v2.md 6.2: a connection that fails, a timeout or an EOF before a complete answer, `503` and `504` are
   retried (up to 5 attempts), with the same key. Every other status is never retried. The scripted answers here are
   `200`, so no retry is expected. A `404` answer is also tried once for every single-request method as a section
   beyond the record (item B below); it is not gating.
3. **A result object's own methods** (`Deployment.status()`: one `GET /v3/deployments/{id}`; `Deployment.wait_ready`: the
   same route polled; the record already lists `wait_ready`). A `Deployment` is not a method of `Cluster` or of a
   collection, so it is reported apart and is not gating.
4. **The stream that reconnects.** v2.md 13.1: "`Watch`: on a transport break it reconnects with `cursor` ...". That is
   inside the record's streams exception.

Documents that show a command line with several calls and are NOT exceptions of an SDK method, because no document says
the SDK method does the same: `nca cert add` (`GET /v3/certificates`, then `POST /v3/certificates`), `nca local-webhook
update` (`GET` then `PUT`), `nca machine drain` (`POST`, then `GET .../drain` until it ends: that one is the record's
`machines.drain`), `nca machine leave`, `nca deploy --wait`. So `certificates.add` is expected to send exactly 1 request,
`POST /v3/certificates`, and `cluster.deploy` exactly 1, `POST /v3/deploy`.

## The scripted part (a scripted HTTPS endpoint with a test CA, `helpers/shared/endpoint.py`)

S0. The public methods are found by introspection (`inspect`, `dir`, no list of names in the check): every public
    callable of `Cluster` and of each collection object reachable from a `Cluster` instance (an attribute whose class is
    defined in the package, recursively: `jobs.runs`). Pass: the set of names found equals the set of names in
    `routes.py` exactly, both ways (a method missing from the table fails the check, a row without a method fails it).
S1. Every row of the table is called on a new `Cluster` for its first call, then once more on the same client. For a
    row of kind "one": the first call logs exactly 2 requests (`GET /v3/info`, then the call) and the second exactly 1;
    each of them has the HTTP method and the path of the table, with the query items the table names (the others
    are not compared), and no other. A row "zero" (`close`, `from_env`, `resources_from_dict`) logs 0 requests and 0
    connections. A row "two" (`tokens.create`, `machines.invite`): the issue request, then `POST /v3/tokens/{id}:confirm`
    with the id of the issue answer, nothing else. A row "poll" (`machines.drain`, `jobs.runs.wait`,
    `Deployment.wait_ready`): the first request is the one of the table, every other request is the polled route of the
    table, and there is at least one of it. A row "stream" (`apps.logs`, `jobs.runs.logs`, `watch`): the first request
    is the route of the table and, for a stream that ends cleanly or is closed after its first line, it is the only one.
    Several arguments are tried for a method where the table lists them (variants).
S2. The second call of each client sends a request again: nothing is answered from a cache. For `apps.status` the two
    answers differ (desired pods 1, then 3) and the second call returns the second one; for `cluster.status`,
    `apps.get` and `apps.list` the same.
S3. Ids. Every legal id arrives as one percent-encoded path segment (RFC 3986: only unreserved characters stay
    literal): opaque ids (machine, run, token, volume, request, deployment) `a:b` as `a%3Ab` and `A.b_c-D:E` as
    `A.b_c-D%3AE` on every method that takes one, also the colon of the action suffix stays (`/v3/runs/a%3Ab:cancel`),
    and `a:b` as the query value `pod_id=a%3Ab`. DNS-label ids (app, job, secret, webhook) of 1 and 63 characters
    arrive unchanged.
S4. Ids that the local rules refuse never reach the endpoint. Values `a/b`, `a b`, `%41`, `a b/c`, `a%41`, `api->db/tcp`
    for every id parameter of every method (app id: 15 methods; job id: 6; secret name: 3; webhook id: 4; opaque ids of
    machines 7, runs 4, tokens 1, volumes 4 with the request id of `done` and `failed`, pods 2): `ValidationError`, 0
    requests, 0 connections, not even the handshake. For the certificate id (`certificates.get`, `.remove`), whose rule no
    document states, the accepted outcomes are a `ValidationError` with 0 requests, or exactly 1 request in which the
    value is one encoded segment (no raw `/`, space or `%`); the outcome is reported.
    The record's examples that no method can show any more: `api->db/tcp` (connection id; the connections collection is
    gone); `a b/c` as `a%20b%2Fc` and `a%41` as `a%2541` (no id kind of 1.2.2 allows a space, a slash or a percent sign,
    so they are refused and never arrive encoded). Only `a:b` as `a%3Ab` stays. This is reported, not judged.
S5. Result objects. Every result object returned by the table's calls is printed (`repr`, `str`), compared (`==` with
    itself and with an equal rebuilt copy where one exists) and every public attribute is read, also those of nested
    objects: 0 requests and 0 connections are added to the endpoint's log.
    Probes, not gating: `.` and `..` as opaque ids; what is sent is printed.
B.  Beyond the record, not gating: the same single-request calls answered with `404 not_found` log 1 request (no retry).

Equal means: the request line's method string equals the table's, the request path (before `?`) equals the table's template
with the id placeholders filled with their percent-encoded value, character for character, and the query items listed
in the table are present with those decoded values.

## The live part (3 controllers and a worker, release `nca-99c364ed`, a counting proxy)

The proxy is a TLS-terminating, request-counting proxy on the host in front of one controller (the same construction as
the one of PYCOR-032: `endpoint.py` with a function answer, a key made for it, every request forwarded with the admin key
and the daemon's answer returned unchanged); it counts requests and connections.

L1. 20 methods are called through the proxy on one client, in this order: `cluster.status`, `cluster.resources`,
    `cluster.metrics`, `apps.list`, `apps.get`, `apps.status`, `apps.pods`, `apps.metrics`, `apps.history`,
    `apps.sources`, `secrets.set`, `secrets.get`, `secrets.list`, `secrets.remove`, `machines.list`, `machines.get`,
    `jobs.list`, `jobs.run`, `jobs.runs.list`, `webhooks.list`. Each logs exactly 1 request with the method and path
    of the table (the first one also the handshake, as in item 1). The proxy's count and the table agree for 20 of 20.
L2. `apps.status(app)` through the proxy returns desired pods N; a second client (direct to the daemon) deploys the same
    app with a different `scale`; at once, within less than 5 s, `apps.status(app)` through the proxy returns the new
    count. 2 status requests reach the proxy, one each, none answered by the client.
L3. 50 result objects returned by live calls are printed and read as in S5 with 0 requests and 0 connections on the proxy.

## The negative control

A copy of the SDK (`cp -rL`, never a link) in which `apps.status` keeps its answer for 5 s per app id and returns it
without a request. Pass for the control: the same check fails in the way the record names: in the scripted part the second
`apps.status` call of S1 logs 0 requests and S2 returns the first answer again; in the live part L2 returns the old count
and L1 or the count of status requests shows 0 for a repeated call. The check on the product must pass the same lines.
After the control `git diff` of the clone is read.
