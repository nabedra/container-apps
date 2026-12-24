# COR-110 expectations (fixed before the counted run, not changed after it)

Record: "Delivery follows the current subscription". The record is binding; this file fixes how each sentence is observed on 1.2.2 and
what "equal" means. Product binary `nca-18e390aa` (sha256 starts `0bff2d56`).

History of this file: a first version was written before any code; the harness was then tried on seeds 1 to 8 on a cluster that was thrown
away (no result of it counts). The trial showed four things that the first version had wrong about the product's own numbers, and the text
below was corrected for them before the counted run: (1) the API `version` of a webhook is the cluster revision of the commit that wrote it; the
number a claim carries (`webhook_claim.revision`) is the stored subscription row's own version, a cluster-wide counter that is never reused, so it is
read from the stored row (`resource.version`), not from the API; (2) after an edit the first event to be re-sent is the first event after the cursor
that matches the *new* filter, which may be an earlier one than the event that was in flight; (3) a delivery list is compared with the receiver's log
only for requests answered at least 2 s before the list was read; (4) a TLS root added to a machine after its daemon has made its first webhook
delivery is not seen (the daemon builds its root store once), so the test CA is installed before any webhook exists on the cluster.

## Reading (the tables of the README, and what they do not cover)

- "Simulated cluster, 3 nodes, 20 seeds": run on the live cluster with its 3 controllers m1, m2, m4 (as decided for records that name a
  simulated cluster). Seeds 1 to 20, `random.Random(seed)`, at most 5 seeds at the same time, each seed with its own webhooks, secrets,
  receivers and apps. API calls of a seed go to a seeded controller; every `list()` is read through all 3.
- `webhooks.deploy(Webhook(name, ...))` is `cluster.deploy(Webhook(id, url=, events=, secret=Secret(name)))` (table). An edit is the same `id`
  with other `url`, `events` or `secret`. `webhooks.remove(name)` is `cluster.webhooks.remove(id)`.
- Not covered by the tables: (1) "an empty list matches every type". 1.2.2 refuses an empty `events` (SDK `ValidationError`; API `400 invalid` at
  `resources[0].events`), also on an edit, so no active subscription with an empty list can be made. The sentence is checked as: the refusal, and that a
  refused edit leaves the subscription as it was. The matching rule for an empty list itself (`subscribed()` in `daemon/src/state/webhook.rs`) is not
  observable through the API and is reported as not observed. (2) "Receivers R1 and R2": two HTTPS listeners in the client container (outside the
  machines), one pair per webhook: R1 is the route before an edit, delete or recreate, R2 the route after. The signing secrets A (R1) and B (R2) are random
  values made in the run, kept in memory, never written. (3) "Delivery hold injector" and "mock transport": the transport is the daemon's real one. The
  injector is in the receiver: *answer hold* (it reads and logs the request and withholds the answer until released, at most 8.5 s because the daemon's
  request timeout is 10 s) and *connection gate* (the listener accepts the TCP connection and parks it before the TLS handshake, so the request is
  read only after the gate opens). (4) "Authorization" is the committed `Claim`; it is read from the stored table `webhook_claim` (webhook, term,
  revision, cursor, event, token) and "cursor" from `webhook_cursor`, by `sqlite3 -readonly` on each controller (a host service the driver calls).
  "Revision of the subscription" is the stored `resource.version` of the webhook row. (5) "Stale acknowledgement" is the 200 answer of a request
  authorized before the edit or delete, given after it.
- Left out because release 1.2.3 replaces them: nothing. No sentence of this record is about `usage.query`, `usage.costs`, prices or price sheets.

## Per seed (all cases run in every seed, in this order; all times from one clock, the client container's)

Events are made by apps with `scale=0`: one cycle = `app.created`, `app.updated` (an env change), `app.deleted`. Filters are random non-empty
subsets of these three exact names. Events of other seeds that run at the same time also reach a webhook if they match; every expectation is
therefore a property of the stream of one webhook computed from the final complete event list `E` (`GET /v3/events`), never from "my own events only".
A "stream" check is: the ids received are strictly increasing and once each, none <= the lower bound, none of a type outside the filter, and every event of
`E` of a matching type between the lower bound and the last id received was received. For A the lower bound is not exact (the webhook starts at the head at
its commit, which lies between the head read just before and just after the deploy call); ids between the two are free.

- **A (matching and filtered events, exact names).** R1 answers 200. Filter `fa`; 2 cycles; wait (40 s) until R1 has the last own matching event.
  A1: the stream check, signed with A only. A2: for every request `X-NCA-Event-Id` equals the body `id`, `X-NCA-Delivery-Id` equals `<webhook>:<id>`, the
  body's `id`, `type`, `data` equal the event of `E`, and the signature `t` is within -1 s and +10 s of the arrival. A3: in the delivery list read at the
  end of the seed, every request answered at least 2 s before the read is `delivered` with 1 attempt.
- **X (empty filter).** SDK `Webhook(..., events=[])` raises `ValidationError`; a raw deploy of `events: []` as a new webhook is `400 invalid` at a path
  containing `events` and the webhook is not in `list()`; a raw edit of A to `events: []` is `400 invalid` and `GET` A afterwards equals `GET` before.
- **B (edit with unread backlog; a failed delivery across an edit).** R1b answers 200 under `fb1`/secret A; 1 cycle; wait until R1b has the last own
  matching event and the stored cursor has reached it. Then R1b answers 500 and 2 cycles are made (the backlog); wait until R1b has answered 500 and the
  stored cursor is the same single value on the 3 controllers in two reads 0.7 s apart: `c_stuck`. B0: the delivery list shows `e*` (the lowest event after
  `c_stuck` that matches `fb1`) `pending`, >= 1 attempt, message containing `500`. Then R2b's gate is closed and the webhook is edited (R2b, `fb2` different
  from `fb1`, secret B). B1: right after the commit the stored cursor is `c_stuck` on all 3 (a matching event exists after it, so it cannot move). B2: `list()` and `get()`
  through each of the 3 controllers show the new url and events and the API version of the commit; the stored revision is higher than before. B3: every claim row
  has the old or the new stored revision, with the cursor `c_stuck` for the old one and an event > `c_stuck` for the new one. B4: at most 1 request reaches R1b
  after the edit's commit (an attempt authorized before it; its delay is reported). Then the gate opens (40 s for R2b to have the last own event matching `fb2` after
  `c_stuck`). B5: the stream check at R2b with lower bound `c_stuck`, signed with B only; every request at R1b signed with A only. B6: if `e*.type` is in `fb2`, R2b
  received `e*` with the same `X-NCA-Event-Id`, `X-NCA-Delivery-Id` and body hash as the failed request at R1b (stable ids on replay); if not, R2b never got it.
  B7: attempts of `e*` in the delivery list equal its requests at R1b plus at R2b. B8: at the end every id received at R2b (answered 2 s before the read) is `delivered`
  and the cursor is at least the last of them.
- **U (accepted but uncommitted across an edit; stale acknowledgement).** Mode `answer` or `gate` and "the new filter contains the held type" or not, by seed
  number (all four combinations occur among seeds 1 to 4 and repeat). R1u holds; filter `fu1`, secret A; 1 cycle; wait until a request is held. U1: on all 3
  controllers the `webhook_claim` row of the webhook has the stored revision, the event `e` in flight and the cursor `c0`, equal on all 3 and equal to the stored cursor.
  Then R2u's gate is closed and the webhook is edited (R2u, `fu2`, secret B). U2: right after the commit the cursor is `c0` on all 3 (or moved only by a skip when no matching
  event exists), `get()` shows the new settings through each controller, the stored revision rose. Then R1u is released (it answers 200: the stale acknowledgement; in gate
  mode the request is read by R1u after the edit's commit) and 1.5 s pass. U3: the cursor is still `c0` on all 3, no `delivered` row of `e` exists, and the claim row now has
  the new stored revision and the first event after `c0` that matches `fu2` (re-authorized under the active settings). U4: R1u received exactly 1 request (signed A; answer mode:
  read before the edit was sent, answered after its commit; gate mode: read after its commit); if `fu2` has `e.type`, R2u receives `e` with the same event id, delivery id and
  body hash as at R1u; if not, R2u never receives `e`. U5: the stream check at R2u with lower bound `c0`, signed with B only. U6: attempts of `e` equal its requests at R1u plus R2u.
  U7: if `e` is in the new filter, at the end the cursor is at least `e` and `e` is `delivered`; if not, `e` is never `delivered`.
- **D (hold across delete and same-name recreate; stale acknowledgement).** Mode `answer` or `gate` by seed number. R1d holds; filter `fd1`, secret A; 1 cycle; wait until a request
  is held. D1: the claim row exists on all 3 with the stored revision and the event `e`. Then the webhook is removed. D2: `list()` through each of the 3 controllers omits it;
  `get` and `deliveries` are `NotFoundError`; on all 3 controllers there is no `webhook_claim`, `webhook_cursor` or `webhook_delivery` row of the name. Then R2d's gate is closed and the
  same name is created again (R2d, `fd2`, secret B). D3: the cursor of the new webhook is the same value `h_new` on all 3, `h_new` >= `e`, no claim row exists, and its stored revision is
  higher than the deleted one's (never reused). Then R1d is released (200; in gate mode the request is read after the recreate's commit) and 1.5 s pass. D4: the cursor is not below
  `h_new` on any controller and equals it when a matching event exists after it; no `delivered` row of an id <= `h_new`; any claim row has the new stored revision and an event > `h_new`;
  R1d received exactly 1 request, signed A, for `e`; `list()` and `get()` through each controller show the new settings. Then 1 cycle is made and R2d's gate opens. D5: the stream check
  at R2d with lower bound `h_new` (nothing committed before the recreated webhook existed, the held event included), signed with B only; R1d got no further request.
- **Z (delete).** Before the end of a seed its 4 webhooks are removed. Each: `list()` through the 3 controllers omits it, `get` is `NotFoundError`. When all seeds are done no `webhook_claim`,
  `webhook_cursor`, `webhook_delivery` or `webhook_dead_letter` row of a `c110-` name is left on any controller (Z-global).

Over all seeds: a state read in which the 3 controllers differ is repeated up to 3 times 0.3 s apart; one that never agrees fails the check that uses it. Concurrency: at most 5 seeds in flight; the
check prints the peak in flight, the overlapping pairs of seeds and each seed's start and end. Faults of the harness (H1 a wait that timed out, H2 an exception in a phase, H3 a hold
that ended by its own timeout) are listed and make the run not count.

## Negative control

`worker-caches-subscription.patch`: in `daemon/src/webhooks/cluster.rs` the leader's worker keeps, per webhook name, the url and the signing secret of the first authorization it made
and uses them for every later one (a worker using its cached subscription to authorize new work). The same `run.sh` and `check.py` on a fresh cluster with that build must fail the
checks that say a request follows the active subscription: B5 and B6 (R2b gets nothing, R1b keeps getting requests signed with A), U4 and U5 (the re-sent event goes to R1u, not R2u), D4 and
D5 (events after the recreate go to R1d, not R2d). The checks that do not depend on the worker (B1, B2, U1, U2, D1, D2, D3, X, Z) are expected to hold in the control as well. A control that fails none of
B5, U4, D5, or fails only by a harness fault, does not count.

## What a seed does not need to show

A request authorized before an edit may reach R1 after it (B4, U, D); that is the sentence, not a failure. "Accepted but uncommitted" is: the receiver has the request (and, in answer mode, will answer
2xx) and the daemon has not committed the cursor.
