# PYCOR-013: expectations, fixed before the first run

Record: "list hides pagination and returns real lists" (rubric `docs/testing/sdk/python/rubrics`, SPEC and PASS text as printed by `show.py PYCOR-013`). Product under test: the Python SDK of this clone (`sdk/python/src`), against the daemon binary `nca-99c364ed` (sha256 starts `92e7d313`). Wire: API v3 (`docs/api/v3.md` keeps the paging rules of `docs/api/v2.md` section 1: `limit` default 100, maximum 1000, `page_token`, answer `{"items": [...], "next_page_token": "..." | null}`, "an SDK `limit=` argument stops early and is also sent as the page size (capped at 1000)"; order by ID ascending except history, runs and deliveries, newest first).

## Reading of the record (1.2.2), before the run

The README table ("How a 1.1 record is read on 1.2.2") maps `crons.list` to `jobs.list`, `crons.runs` to `jobs.runs`, `registries` and `Connection` away. The table has no row for the other lists. Found by introspection of every public class of the package (return annotation `list[...]`, `tuple`, `Sequence`, `Iterator`, `Stream`; script `inventory.py`) and mapped here in writing:

| The record's call | On 1.2.2 | Path | Pages | `limit=` |
|---|---|---|---|---|
| `apps.list` | `apps.list(labels=)` | `/v3/apps` | yes | no |
| `machines.list` | `machines.list(labels=, state=)` | `/v3/machines` | yes | no |
| `secrets.list` | `secrets.list()` | `/v3/secrets` | yes | no |
| `registries.list` | gone: 1.2.2 removes the registries collection (`release-1.2.2.md`, v3.md "every method on `/v3/registries` ... answers `404`") | none | | |
| `connections.list` | gone: the separate connections collection is removed, `connects_to` on the source app (README table, v3.md) | none | | |
| `volumes.list` | `volumes.list(state=, app_id=)` | `/v3/volumes` | yes | no |
| `crons.list` | `jobs.list()` | `/v3/jobs` | yes | no |
| `crons.runs.list` | `jobs.runs.list(job_id=, state=, limit=)` | `/v3/runs` | yes | yes |
| `tokens.list` | `tokens.list()` | `/v3/tokens` | yes | no |
| `webhooks.list` | `webhooks.list()` | `/v3/webhooks` | yes | no |
| `apps.pods` | `apps.pods(app_id)` | `/v3/apps/{id}/pods` | yes | no |
| `machines.pods` | `machines.pods(machine_id)` | `/v3/machines/{id}/pods` | yes | no |
| `apps.history` | `apps.history(app_id, limit=)` | `/v3/apps/{id}/history` | yes | yes |
| `apps.deliveries` | gone: "Drop `Pod.kind`, `apps.deliveries` and handler deliveries" (`plans/1.2.0/jobs.md`), "handler deliveries ... have been removed" (v3.md) | none | | |
| `webhooks.deliveries` | `webhooks.deliveries(id, limit=)` | `/v3/webhooks/{id}/deliveries` | yes | yes |
| (not in the record) | `apps.sources(app_id)` | `/v3/apps/{id}/sources` | yes | no |
| (not in the record) | `certificates.list()` | `/v3/certificates` | yes | no |
| (not in the record) | `usage.query(start, end, ...)` | `/v3/usage` | yes | no |
| (not in the record) | `usage.costs(start, end, ...)` (`POST`, own loop in `_usage.py`) | `/v3/usage:costs` | yes | no |
| (not in the record) | `apps.remove(app_id)` returns `list[Change]` from one `DELETE` answer | `/v3/apps/{id}` | no | no |

So 16 paged list calls and 1 list from a single answer are covered by the scripted part; the 3 calls of the record that no longer exist are named and not tested. Not lists and therefore outside the record: `apps.logs`, `jobs.runs.logs` (log streams), `cluster.watch` (event stream), `Cluster.resources_from_dict` (a local `tuple`, no request).

Two more points the README table does not cover, named here and not counted as a change of the record:

1. Run retention. The record asks for "250 runs" of one job and a `list()` over them. The cluster keeps the newest 100 finished runs of each job (`docs/api/v2.md` line 966, "the newest 100 finished runs of each cron (by `created_at`) are kept; an older one is deleted when a run of the cron finishes and then answers `404`"; `daemon/src/state/decl_cron.rs` `RUNS_KEPT = 100` and `trim_runs` at commit `99c364ed`; v3.md says only that finished runs stay in the history). Read with the table (cron is job): 250 runs of one job leave 100. So the live part starts 250 runs of one job, reports what the cluster kept, and to read 250 kept runs through `jobs.runs.list()` it also starts 100 runs of a second job and 50 of a third (3 jobs: 100 + 100 + 50 kept). This adds runs; it changes no bound of the record.
2. `jobs.runs.list()` with no `job_id` lists the runs of every job (v3.md "Run history": `GET /v3/runs?job_id=...&state=...`).

## Definitions (fixed)

- A request is one HTTP request that the SDK writes to a connection, counted client side by wrapping `_Conn.send_all` of the transport and reading the request line (`METHOD target`) of the bytes it is given; the handshake `GET /v3/info` is counted apart and is not a list request. In the scripted part the endpoint's own log must give the same count (path other than `/v3/info`). Live, the TLS stays end to end: a counting TCP proxy on the host forwards to controller m1 and counts connections and bytes in each direction.
- `L` is the page size the server uses for the call: the `limit` of the request when it has one (at most the server's cap), otherwise the server's default. The scripted server's default is 100 (as the daemon's) unless a case says otherwise; the live daemon's is read from its first raw page.
- Raw pages (live): the pages of the admin API read by `http.client` with the admin key, with no SDK code, following `next_page_token` to `null`; the same path and query as the SDK's first request, without `page_token`.
- "Equal order": the list of keys of the SDK's result equals the concatenation of the raw pages' keys, element by element.
- A result is "a real list" when `type(result) is list`, every item is an instance of the call's class (never a `dict`), and neither the result nor the item class has an attribute or field named `next_page_token`, `page_token`, `cursor` or containing `page`.
- "Sends no request" for iterating, indexing and `len()`: after the call returned, the client-side count of sent requests and the endpoint's request count (scripted) or the proxy's connection count and client-to-server byte count (live) do not change across: `len(r)`, `r[0]`, `r[-1]`, `r[len(r)//2]`, `r[1:3]`, `for x in r`, `list(r)`, `iter(r)`, `reversed(r)`, `x in r`, `r == list(r)`, `bool(r)`, `repr(r)`; live, followed by 2 s of idle.

## Scripted part (scripted HTTPS endpoint, `helpers/shared/endpoint.py`)

The server pages like the daemon: tokens opaque (`pc1.` + base64), bound to the path and the query without `limit`/`page_token` (a token sent with another query or path answers `400 invalid`); a token not issued answers `400 invalid`; page size `min(limit or default, cap, 1000)`. Items are served in a fixed order that is not sorted by their key, so a client-side sort or reversal shows. Modes: normal (the page that holds the last item has `next_page_token` null) and "empty last page" (the page that holds the last item carries a token whose page is empty with token null).

S1. Every paged call of the table, each with these cases of the server and N items (key distinct): N=0; N=1; N=250 with default 100 (pages 100, 100, 50); N=200 (pages 100, 100, last page full, token null); N=250 in "empty last page" mode; N=200 in "empty last page" mode; N=250 with a server cap of 7; N=1050 with default 100 (11 pages); N=2500 with default 1000 (3 pages). For each: the result is a real list; items are `N` in the server's order, each key once; the number of list requests equals the number of pages the server had to serve to reach the end, which is `max(1, ceil(N/P))` (+1 in "empty last page" mode when N>0), P being the page size in force; the first request has no `page_token`; every later request has the `page_token` the previous answer carried and the same query otherwise; exactly the same count at the endpoint's log and client side; then "sends no request" holds.
S2. The filters of the call (`labels`, `state`, `app_id`, `job_id`, `group_by`, dates) are sent on every page with the same value (N=250, default 100).
S3. `limit=` (history, runs, webhook deliveries; N=250 and the server cap 1000, default 100): `limit` in 1, 5, 99, 100, 101, 150, 250, 251, 1000, 1001, 1500; plus N=2500 with limit 1000, 1001, 2000, 2500, 3000; plus N=250 with a server cap of 7 and limit 5, 7, 8, 20, 300; plus N=0 with limit 5. For each: the result holds exactly `min(limit, N)` items and they are the first `min(limit, N)` of the server's order; the `limit` query value of every request is `min(limit, 1000)`; the number of requests is `max(1, ceil(min(N, limit)/P))` where `P` is `min(limit, 1000, cap)`, plus 1 only when the server is in "empty last page" mode and `N < limit` (the SDK cannot know the end without that page); in particular no request is made once `limit` items are held, whether the last page carries a token or not. A `limit` below a page, equal to a page, above a page and above the number of items are all in the set. "Sends no request" holds.
S4. `apps.remove` returns a real list of `Change` after exactly 1 request, for a body with 0, 1 and 3 changes.
S5. A call made on a closed client or refused argument (`limit=0`) sends 0 list requests (not a judged sentence of the record; recorded only).

## Live part (cluster of 3 controllers and 1 worker from `~/nca123/bin/live`, binary `nca-99c364ed`)

L0. Preflight: 4 machines active, 3 voters, a leader, quorum. `uptime` recorded at the start and the end.
L1. 250 secrets (names `p13-sec-NNN`, set in a shuffled order, values random and never stored). `secrets.list()` through the counting proxy: a real list; 250 distinct names; equal to the raw pages' order (raw read with the default page and again with `limit=7`; the two raw orders must be equal); the number of list requests equals the number of raw pages, which is 3 if the daemon serves 100, 100, 50 (the page sizes of the raw read are recorded); the first request has no `page_token`, the others have one; "sends no request" holds (client count, proxy connections, proxy up bytes).
L2. An app with more than 5 revisions (7 deploys with a changed environment variable): `apps.history(app, limit=5)` returns 5 items, equal to the first 5 raw items (newest first), after exactly 1 request whose line has `limit=5` and no `page_token`. Also `limit` equal to the number of revisions, above it and `None`: items equal the raw prefix, 1 request each.
L3. Jobs that end at once (`command=["true"]` on the fixture's busybox): 250 runs of job A, 100 of job B and 50 of job C, started one after another at one start every 0.5 s (the shared laptop sets the rate), each `jobs.run` outcome recorded (class and code of a refusal). A poller reads the raw API once a second for the number of `pending` and `running` runs; the largest `running`, the largest `pending + running` and the largest overlap computed from the kept runs' `started_at`/`finished_at` are reported (not judged). What the cluster keeps is reported against the retention rule above (expected: job A keeps 100 of its 250; the ids of the 150 dropped runs answer `NotFoundError`; job B 100; job C 50). Then, whatever the cluster kept: `jobs.runs.list()` is a real list equal to the raw pages' order (newest first), request count equal to the raw page count, "sends no request" holds; `jobs.runs.list(job_id=A)` likewise (its 100 items are exactly one default page: the raw page count, 1 or 2, is what is expected); `jobs.runs.list(limit=L)` for L in 5, 100, 150, 250 and 400 equals the raw prefix of length `min(L, N)` read with the same `limit`, with the number of requests the raw read needed to hold that prefix (the smallest number of raw pages whose items reach `min(L, N)`, or all raw pages when `N < L`), and the `limit` of each request line `min(L, 1000)`.
L4. Sweep of the other paged calls that the live cluster can answer (`machines.list`, `apps.list`, `jobs.list`, `tokens.list`, `volumes.list`, `certificates.list`, `webhooks.list`, `apps.pods`, `machines.pods`, `apps.sources`, `usage.query`): for each, a real list equal to the raw pages (read with the path and query of the SDK's first request), request count equal to the raw page count, "sends no request" holds. `usage.costs` needs a deployed price sheet, which this cluster does not have: not run live.
L5. Every number above comes from the files kept in `evidence/assets/PYCOR-013/`: the client-side request log (request line, with each `page_token` shown only as its length and the first 6 hex of its sha256), the proxy's connection and byte counters at each mark, the raw pages' keys.

## Negative control

A copy of `sdk/python/src` (made with `cp -rL`) in which `Transport.paginate` and `_common.items_of` return a `collections.abc.Sequence` that fetches its pages on the first iteration, index or `len()` (the record's "lazy sequence"). The same `check.py`, both parts, must exit non-zero, and the failing expectations must include: the result is a real list (type), and "sends no request" after the call (the count changes at the first `len()`/iteration). `usage.costs` has its own eager loop and is not changed by this mutant (it must still pass: named in the note).

## Not judged and not covered (written in advance)

- `webhooks.deliveries` and `usage.costs` are scripted only: no webhook delivery and no price sheet exists in the live cluster.
- The retries of a failed page (a 503 in the middle of a read) and malformed tokens belong to PYEDGE-008 and PYFT-011; not part of this record.
- The count of runs that overlapped is measured by sampling once a second (and by the kept runs' intervals), so a shorter overlap can be missed.
