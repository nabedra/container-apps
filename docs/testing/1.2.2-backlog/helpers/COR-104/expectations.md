# COR-104 expectations (fixed before any run)

## Changes for the round of 2026-12-23 (product `b1995a73`, written before its runs)

The expected multiset, every count, every pause, the 60 s of the readiness failure, the 20 seeds, two waves of 10 and the
control are unchanged. Three things of the check changed, each because of how the check drove the cluster, none of the
product:

1. A request answered `503` with no leader is sent again for up to 30 s. Every such retry is counted and printed
   (`RETRY503`, `retries.jsonl`, `retries_503_no_leader` in `summary.json`). No other answer is retried. Each send of one
   request carries the same `Idempotency-Key`, so a write that had committed is answered again rather than made a second
   time by the check itself; an event the product sends twice for one request still counts as extra.
2. The scheduled job's expression is no longer `* * * * *` but one minute of one day in UTC (`M H D Mon *`), 60 to 120 s
   after the deploy that declares it: it is due once in the run, however long the check takes. The check no longer pauses
   the job; it waits for the run to finish. A second `run.started` or terminal event of `sched` would count as extra.
3. So the API row asks, in place of "sched paused", that the one run of `sched` has `trigger` `schedule` and
   `scheduled_at` equal to that minute.

Below, "schedule `* * * * *`" and "paused as soon as its first run has ended" are read as item 2 says.

## Changes for the second attempt (on `nca-be1fcf99`, written before its runs)

These are the only changes of the check since the first attempt. No row, bound, count, pause or setup else changed.

1. The expectation of the `route` scope is reading A of point 7: the removal of the app commits `app.deleted` and no
   route-scoped event, so `route.failed` of route `a` is expected once per seed. The reading B row and its second expectation
   are removed. Reason: it was decided that the record's sentence on a removed app is the rule ("a route that a deploy adds or
   drops, or that goes with a removed app, commits ... no route-scoped event"); `route.failed` stays for an app still declared
   with the route that has no ready pod left. The product was changed accordingly (`fix/route-event-on-remove`, merged).
2. The two ingress rows that were made informational before the first product run stay informational (`INFO`, not counted):
   the other ingress machine right after the first 200, and route b right after its `route.ready`. Reason: they were never
   part of these expectations.

The data key of run events is `job_id` (the 1.2 name of `cron_id`), as point 2 read it; `docs/api/v2.md` says `job_id` too
since the same merge.

Record text (frozen): "Each cause commits exactly one event of its type naming its subject. Route: `route.ready` when an
ingress machine first serves it with a ready pod; `route.failed` when its app has no ready pod after having had one; a route
that a deploy adds or drops, or that goes with a removed app, commits the app's `app.created`, `app.updated` or `app.deleted`
and no route-scoped event (`route.created` and `route.deleted` are not v2 events). Cron run: `run.started` per attempt, then
exactly one of `run.succeeded`, `run.failed`, `run.cancelled` per run, with `data` `{run_id, cron_id, attempt, exit_code,
message}` and `app_id` the cron's app or null." Pass: per seed the events of the `route` and `run` scopes equal the expected
multiset per type and per subject, 0 missing and 0 extra; the live route steps give the same events; the control that emits
`run.started` once per run misses 1 event per seed.

## Readings written down before the run

1. "Simulated cluster, 3 nodes, 20 seeds" is run on the live cluster of 3 controllers (m1, m2, m4) and a worker (m3) with 2
   ingress machines (m1, m2), as `INPROCESS.md` decides. "The live cluster, 3 machines: the route steps once, with real
   ingress" is therefore the same steps: every seed performs them on that cluster with real ingress (plain HTTP on port 80 of
   m1 and m2, `https=False`, no certificate). No separate smaller run is made.
2. README table: `Cron(...)` is `Job(schedule=...)` or a manual `Job`; `crons.runs.trigger` is `POST /v3/jobs/{id}/runs`;
   cancel is `POST /v3/runs/{id}:cancel`; `CronRun` is `JobRun`. NOT in any table: the `data` key `cron_id` of the run events.
   The daemon writes `job_id` (`daemon/src/state/decl_cron.rs` `sync_run`). Read as `job_id`: the data keys expected are exactly
   `run_id`, `job_id`, `attempt`, `exit_code`, `message`.
3. NOT in any table: "`app_id` the cron's app or null". A job has no app on 1.2 (it has `connects_to` only), so `app_id` of every
   run event is expected null. The "cron's app" half is not tested.
4. "A cron run retried once": a manual job with `retries=1` whose command exits 3 after 3 s: attempt 1 fails, attempt 2 fails,
   the run ends `failed`. A run that succeeds after its retry is not made (a job container has no per-attempt state).
5. "An app whose only pod stops being ready (its `ready` probe fails for 60 s) behind a route": the app's `health` path is
   probed with `?probe=ready` (readiness) and `?probe=live` (liveness) (`daemon/src/state/deploy.rs` `probes`). The app's
   handler returns 503 to `?probe=ready` for 60 s after a request to its own control path, and 200 to `?probe=live`, so the
   container is not restarted. The control request goes through the route, with real ingress, while the route is ready.
6. "A route added by a deploy and dropped by the next": the app gets a second route in one deploy, the check waits until that
   route is served (its `route.ready`), and the next deploy drops it. It is read that the added route is also a route that an
   ingress machine "first serves with a ready pod", so it commits one `route.ready` besides the app's `app.updated`.
7. "Goes with a removed app": the app (one pod, ready, route `a` still declared) is removed with `DELETE /v3/apps/{id}`.
   It commits `app.deleted` and no route-scoped event (reading A of the first attempt, decided to be the rule; see the
   changes above).

## Expected multiset for one seed (seed N, ids `c104-sNN-...`)

App `c104-sNN-web`, one pod, route `sNN-a.c104.test` ("a") from the first deploy, route `sNN-b.c104.test` ("b") added by the
second deploy and dropped by the third. The pod's readiness fails once for 60 s after a is ready. Then the app is removed.

| type | subject | count |
|---|---|---|
| `route.ready` | web, domain a | 1 |
| `route.ready` | web, domain b | 1 |
| `route.failed` | web, domain a | 1 |
| `route.failed` | web, domain b | 0 |
| `app.created` | web | 1 |
| `app.updated` | web | 2 (the add of b, the drop of b) |
| `app.deleted` | web | 1 |
| `run.started` | job `ok` | 1 (attempt 1) |
| `run.succeeded` | job `ok` | 1 (attempt 1, exit_code 0) |
| `run.started` | job `retry` | 2 (attempts 1 and 2) |
| `run.failed` | job `retry` | 1 (attempt 2, exit_code 3) |
| `run.started` | job `cancel` | 1 (attempt 1) |
| `run.cancelled` | job `cancel` | 1 (attempt 1, exit_code null) |
| `run.started` | job `sched` | 1 (attempt 1) |
| `run.succeeded` | job `sched` | 1 (attempt 1, exit_code 0) |

Jobs: `ok` (manual, `sleep 3; exit 0`), `retry` (manual, `retries=1`, `sleep 3; exit 3`), `cancel` (manual, runs until
cancelled, cancelled after it is `running`), `sched` (schedule `* * * * *`, `sleep 3; exit 0`, paused as soon as its first run
has ended; exactly one run is expected). Each job has exactly one run. Per seed: 12 route and run scope events
(2 route.ready, 1 route.failed, 5 run.started, 4 terminal) plus the 4 app-scope events of the web app.

Further expectations, per seed, each a pass or fail row:

- Subject and data: every `route.ready` and `route.failed` of the web app has exactly the data keys `app_id`, `route_id`,
  `domain`, `path` (and `message` for `route.failed`, non-empty), envelope `app_id` = the web app; `route_id` is the same for
  the `route.ready` and `route.failed` of one domain and differs between domains a and b. Every run event has exactly the keys
  above, envelope `app_id` null, `run_id` equal to the run the API lists for that job, `job_id` the job.
- Order: for domain a `route.ready` < `route.failed` (event ids); `app.created` < `route.ready` a; the 60 s failure comes
  between them; `app.updated` (add) < `route.ready` b < `app.updated` (drop); `app.deleted` after the drop. For each run:
  every `run.started` < its terminal event; the attempts of the started events are 1..n in order; the terminal event carries
  the last attempt.
- The route observed through the ingress: 200 before the failure, 503 at some poll during the 60 s, 200 again after it.
- API cross-check: the 4 jobs each list exactly 1 run; states `succeeded`, `failed` (attempts 2, exit code 3), `cancelled`,
  `succeeded`.

Global, over the whole window of the 20 seeds:

- No event of type `route.created`, `route.deleted` or starting with `job.`.
- No `route.*` or `run.*` event whose app or job does not belong to a seed (0 extra).
- The list of events after the window's first cursor is identical (id, type, app, machine, data) when read through each of
  the 3 controllers; ids strictly increasing, no duplicate.
- The leader is read from `nca cluster status` at the start and the end and written down.

Seeds are 1 to 20. A seed (`random.Random(seed)`) fixes: which controller takes each API call, which ingress machine takes each
request, the order in which the three manual runs are triggered, and the pauses (0 to 3 s) between steps. Seeds run in two
waves of 10 on separate ids. Nothing in the expectations depends on a time bound.
