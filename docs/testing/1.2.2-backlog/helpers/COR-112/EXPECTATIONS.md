# COR-112 expectations (written before the first run, not changed after)

Record: "Test send makes one delivery". Read on 1.2.2: `cluster.webhooks.test(id)` is `POST /v3/webhooks/{id}:test`;
`webhooks.deploy` is `cluster.deploy(Webhook(...))`; the webhook's `name` is its `id`; the "simulated cluster, 3 nodes, 20
seeds" is run on the live cluster with 3 controllers (m1, m2, m4), as decided for records that name an in-process cluster.
Not covered by the reading table: (1) the v3 webhook URL must be `https`, so the 200, 503 and "not listening" receivers are
HTTPS endpoints in the client container (outside the machines) with a test CA trusted by the machines; (2) the record's
"webhook's cursor" and "next delivered event" are read from the stored `webhook_cursor` table of each controller and from what
the webhook delivers after real events are made; (3) "event log's newest cursor" is the highest `id` of `GET /v3/events` and
`MAX(seq)` of the `event` table of each controller.

Left out because release 1.2.3 replaces them: no sentence of this record is about `usage.query`, `usage.costs`, prices or
price sheets.

## Run

20 seeds (1 to 20), `random.Random(seed)`: event filter, number of real events made before the baseline (0 to 2), order of the three
cases, controller that takes each test call, a delay before each call and a start offset. Per seed 3 webhooks:
`cor112-sNN-ok` (receiver answers 200), `-busy` (503), `-dead` (the URL's port has no listener). 3 extra webhooks (answers 204, 404, 302)
are reported only. All 60 calls of the 20 seeds start together (20 threads, 3 calls in a row each) and must overlap.
Baseline after the 200 webhooks received their real events, the 503 and dead webhooks were registered (they start at the event head)
and 25 s passed. Then 60 test calls, then 30 s after the last answer, then the state again, then real events (`app.created`,
`app.deleted` of one app with scale 0) and 25 s of watching what each webhook delivers.

## Checks (all required unless named info)

- C1: ok webhook: `ok` true and "200" in `message`; busy: `ok` false and "503" in `message`; dead: `ok` false, no exception, `message` non-empty,
  not starting with "receiver answered", and containing "connect" or "refused" (case ignored). 60 of 60.
- C2: per ok and busy webhook the receiver has exactly 1 request since the test phase began, it arrived between the call's send and answer,
  its event type is `webhook.test` with id 0; for busy there is 0 request after the call's answer, up to the window end, which is at
  least 30 s after the last answer (C2c). C2b: in all, 43 requests (20 + 20 + 3 extras), all of type `webhook.test`.
- C3: after each of the 60 calls, `GET /v3/events` with the baseline head as cursor returns no event, from the controller that took the call and
  from another controller; the newest id after the window equals the baseline head.
- C4: after each call the webhook's `deliveries` equals the baseline list (raw), and no delivery id ends in `:0` (a test is event 0);
  after the window the deliveries of all 63 webhooks equal the baseline.
- C5: in each of the 3 controllers' `state.db`, every table except `applied` has the same rows (count and hash) before and after.
  `applied` moves by itself on an idle cluster (measured on this cluster before the run: only `applied` changed in 30 s on all three).
  C5b (info): the three controllers' tables are equal to each other.
- C6: the `webhook_cursor` rows are equal before and after on each controller and equal across controllers; C6b: `webhook_claim`, `webhook_delivery`,
  `webhook_dead_letter` equal before and after.
- C7: the API lists `events`, `webhooks` (with versions), `secrets`, `apps`, `jobs`, `deliveries` of 63 webhooks and the cluster status
  revision are equal before and after.
- C8 (the webhook's next delivered event): after the real events, for each of the 60 webhooks the expected next event is the lowest
  event after the baseline whose type matches the webhook's filter. ok: the first real request has that id and the webhook's
  deliveries after the baseline are exactly the matching events, all `delivered`; busy: the first real request has that id and its delivery row is not
  `delivered`; dead: no request and the row with that id is not `delivered`. For busy and dead the `webhook_cursor` row after the real events equals the baseline row.
- H1 (harness): at least 2 calls in flight at once, and overlapping calls of different seeds exist. H2: calls went to the leader and to followers.
  H3, H4 (info): the receiver is outside the machines; each request came from the controller that took the call.
- Live: the 200 and 503 answers above come from an HTTPS receiver outside the cluster (the client container, `<subnet>.30`).
- Negative control: a daemon whose `:test` also appends a `webhook.test` event (`test-appends-an-event.patch`) must fail C3 (a new event after the
  baseline, the newest cursor moves). The same `check.py` is run on it.
- Not run: connections counted on the closed port (no listener to count), so "a failed test is not retried" is observed only for the 503 receiver.
