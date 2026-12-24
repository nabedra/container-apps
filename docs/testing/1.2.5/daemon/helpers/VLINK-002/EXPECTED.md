# VLINK-002: expectations, fixed before the first run

Product under test: `release/1.2.5` at `8a44782f`, release build `~/nca127/rel/nca-125-5b6b96b6` (no product
change between `5b6b96b6` and `8a44782f`). Controls of the added route are built from `8a44782f` with
`probe.patch` (parts 4 and 5) and `control.patch` (the same route, and `PARALLEL = 1` in
`daemon/src/link/mod.rs`, so that requests are carried out one after the other).

## Readings where texts do not say the same, or do not say enough

1. Specification "returns the status, the headers and the body that a direct client would get": checked
   literally, every header of both answers is listed and compared. My reading for the headers: `date`,
   `content-length`, `transfer-encoding`, `connection` and `keep-alive` belong to the connection that carried
   the answer and not to the answer of the API (`docs/api/v3.md` says "The answer has the status, headers and
   body a direct client would get"; a link has no connection to the API). A difference in one of them is
   reported as such. Any other header that is missing, added or has another value is a difference.
2. (1) "apart from IDs, names, times and measured quantities": the classes are fixed in "Equal" below.
   Revision numbers and cursors are IDs: the cluster's revision advances with every write of either pass, so
   two passes on one cluster cannot have equal ones.
3. (3) "a log read with `follow`": `docs/api/v3.md` and the plan refuse any `follow` parameter,
   `follow=false` included. The check of the sentence is `follow=true`; `follow=false` is recorded only.
4. (5) "within 5 s": counted from the moment the website has the 20 requests, not from the moment the
   cluster fetched them (the strict reading; a website that answers at once adds up to 2 s).
5. "Every route works": shown for the requests of the list, for a sweep of GET routes, and for the added
   route. Write routes outside the list are not called (VLINK-003 sends one request per route).

## Fixture

Shared fixture of `helpers/shared/` unchanged: 3 controllers (`nca-l2-*`, `172.31.182.0/24`, platform
`198.18.182.0/24`), no worker, `nca setup <token a, scope admin>` on m1, website answering at once. The
direct client is `clients.Direct` of the fixture run in the client container on the cluster's network
(`relay.py`), with the admin key. It sends a unique `Idempotency-Key` with every write, as the cluster does
for a link's write. Fresh names: prefix `vd` (direct pass) and `vl` (link pass), same length.

## Equal (1)

Each compared step of the direct pass against the step with the same number of the link pass: HTTP status,
error code, JSON body (NDJSON as a list of objects) and headers. Before comparing:

- names: `vd<x>` and `vl<x>` both become `<x>`;
- IDs (value replaced when not null): `id`, `pod_id`, `machine_id`, `run_id`, `deployment_id`, `request_id`,
  `leader_id`, `voter_ids`, `addresses`, `revision`, `cursor`, `next_page_token`, `incarnation`, `version` of
  `GET /v3/apps/{id}` and `/v3/jobs/{id}` (it is the revision), `req_...` and collected IDs inside texts;
- times (not null): `created_at`, `updated_at`, `started_at`, `finished_at`, `expires_at`, `timestamp`,
  `idle_since`, `last_seen`, `deadline`, RFC 3339 texts;
- measured (not null): `cpu_usage`, `memory_usage`, `pending_ms`, `usage`, `custom`, `disk` under
  `resources`;
- headers: `x-request-id`, `date`, `content-length`, `x-nca-event-cursor`, `etag` values replaced; the names
  are compared.

Null against a value is a difference. A field present on one side only is a difference. Everything else
(secret `version`, `generation`, pod counts, states, messages, resources) must be equal.

Expected statuses of both passes: 2xx for every step, except `GET` of the deleted app (404 `not_found`), the
invalid declaration (`scale.min` 3 > `scale.max` 1: 400 `invalid`), the unknown app (404 `not_found`) and the
reused `Idempotency-Key` with another body (409 `conflict`). No wait in a pass runs out (150 s).

Steps: deploy app, deployment status (after polling until ready), app status, app, pods, logs, metrics (after
the first usage sample), stop, status, pods, start, status, restart, status, deploy new version, deployment
status, status, app, history, rollback to the first revision, status, app, delete, app after delete, deploy
job, run job, run, runs, run logs, set secret, list secrets, set quota, read quota, list machines (once
nothing is allocated), invalid declaration, unknown app, keyed deploy, same key with another body. Between the
passes the direct client removes the first pass's jobs, secret and quota.

## (2)

A portless app waits 45 s after its start, then prints `line 1` to `line 600`, one each 100 ms (paced by
`/proc/uptime`), then sleeps. The website queues `GET /v3/apps/vtick/logs?tail=100` through the link every
2 s from the moment the deployment is ready, until 3 reads after it has had `line 600` (at most 180 s). Per
answer, in the order of the reads, it keeps the entries (timestamp, pod, stream, message) it does not have.

- The messages kept are exactly `line 1` ... `line 600`, in this order, none twice, none missing.
- Every read is answered 200; no answer has more than 100 lines.
- The app's own rate: mean gap between lines 99 to 105 ms, `line 1` to `line 600` in 59.9 to 62.0 s
  (the direct client's read of the whole log). The reads: 1.5 to 2.5 s apart.
- Before the deploy: 1-minute load below 8 (waited for up to 30 min, then run and said).

## (3)

A portless app prints 6,000 lines of about 1,000 characters. Precondition: the direct client's read with
`tail=100000` is 200 with more than 4,194,304 bytes.

- Through the link, `follow=true` on the app's logs: 400 `invalid` (also recorded: the same on events and on
  run logs).
- Through the link, `tail=100000`: an error (status 413, code `invalid` by `docs/api/v3.md`) whose message
  says `ask for less`.
- The next requests work: `GET /v3/info` 200, and `tail=10` 200 with the body the direct client gets.
- Recorded: `tail=3400` (below 4 MiB) is 200 with the body the direct client gets.

## (4), (5): build with `probe.patch`

Precondition: the direct client gets 200 from `GET /v3/link-probe` after at least 20 s. `website.py` is the
file of `8a44782f`.

- (4): through the link, 200 `{"probe":true}`, at least 20,000 ms after it was queued.
- (5): 1-minute load below 8 first. 20 requests queued together (one answer carries them): the added route
  first, then 16 GETs and 3 writes. The other 19 are answered 2xx within 5,000 ms of being queued; the added
  route is answered 200 after at least 20,000 ms.

## Negative control: build with `control.patch`

The same run as (4) and (5). Expected: (4) is answered as before, and (5) fails: fewer than 19 of the others
are answered within 5 s (all of them should wait for the 20 s route).

## Also recorded, no sentence of the criteria depends on it

The sweep of GET routes (same objects, so IDs must be equal; times, measured values and request IDs masked)
and reading events by their cursor through the link (equal to the direct read of the same range).
