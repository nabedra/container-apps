# EDGE-009 expectations (written before the first run)

Record text: `python3 ~/nca123/bin/show.py EDGE-009` (binding). Nothing below was changed after the run started.

## Reading of the record

| The record says | Read as | In a table? |
|---|---|---|
| "Simulated cluster, 3 voters" | The live fixture cluster: controllers m1, m2, m4 are the 3 voters (`/v3/cluster/status`: 3 `voter_ids`), m3 is a worker. The in-process harness does not run on 1.2 (`INPROCESS.md`). | the run's own rule, not the README table |
| "500 events" | The committed event log has head id 500 exactly when the checks start. Events are made by deploys of apps at `scale=0` (no pod) and by changing one `env` value of an existing app. | no table |
| "log trimmed below event 100" | The retained log starts at event id 100: events 1..99 are gone, 100..500 are kept. Read from the daemon (the first item of a page without cursor), on all three controllers. The unmodified daemon cannot be made to trim: `event_retention` is a constant of 7 days (`daemon/src/lib.rs`, `NodeConfig::default`) and the leader trims on a 60 s tick. So the daemon under test is the source of `2d68f36e` with two constants changed (`event_retention` 400 s, `housekeeping_interval` 5 s): `retention.patch`. The code that answers the request (`daemon/src/api/v2/events.rs`, `events/mod.rs`) is unchanged. | no table (PYFT-010 did the same with 5 s) |
| `/v2/events` | `GET /v3/events` (README row 1; the page mode and the cursor rules are in `docs/api/v2.md` 12 and 13.1, which v3.md keeps) | yes (row 1) |
| "page 2 with `limit=50` from cursor 200" | Page 1 is `GET /v3/events?cursor=200&limit=50` (events 201..250). The token T "of page 2" is the `next_page_token` of page 1, the token that starts page 2 (events 251..300). Reading B, checked too and held to the same expectations: the `next_page_token` of page 2 (starts page 3, events 301..350). | no table; two readings, both run |
| "events 200 to 499 once each" through `cluster.watch(cursor=200)` | `cursor` means "events with id greater than cursor" (`docs/api/v2.md` 12.1/13.1: "Return events with `id > cursor`"), and event ids start at 1. So events 201..500 are expected: 300 events, the same number the record counts (200 to 499 is 300). The off-by-one is the record's counting from 0. | no table |
| `CursorExpiredError` through the SDK | `cluster.watch(cursor=50)` raises `CursorExpiredError` on the first `next()` (the SDK has no page-mode event list); the page-mode answer of the daemon for a cursor alone is `410 cursor_expired` (raw request) | no table |

Left out as the brief says: nothing in the record is about `usage.query`, `usage.costs`, prices or price sheets.

## Fixed before the run

Seed: 20261220 (Python `random.Random(seed)`): it shuffles the order of the 3 controllers and, within each controller, the order of the three variants and the choice of the wrong cursors of the traversal. The run log writes the seed and every draw.

Setup (not a sentence of the record, a precondition; if it fails the run does not count): 3 voters; the leader id is recorded; head id exactly 500 and the first retained event id exactly 100 on all three controllers, before the first request and after the last one of the checks (neither moved).

Per controller X (m1, m2, m4), each once, in the seeded order, raw HTTPS with the standard library only (TLS verified against the CA of the key's metadata), key never printed or stored:

1. `P1 = GET /v3/events?cursor=200&limit=50`: 200, 50 items, ids 201..250 consecutive, a `next_page_token` T.
2. `R = GET /v3/events?limit=50&page_token=T` (T alone): 200, ids 251..300, a next token.
3. `V0 = ...&page_token=T&cursor=0`, `V400 = ...&page_token=T&cursor=400`, `V50 = ...&page_token=T&cursor=50` (cursor 0 and 50 are below the retained log, 400 is after the page): each answers 200, and status, body bytes and all response headers except `Date` and `X-Request-Id` equal those of R. "Equal" is bytes: the SHA-256 and length of the body, and the header list. Not one of them has code `cursor_expired` (status 410). R is requested a second time after the variants and equals the first R (the page is stable, so a difference would be a difference of the request).
4. Cursor alone: `GET /v3/events?cursor=50&limit=50` answers `410` with the error code `cursor_expired` and no `items`. `cursor=99` (first retained event is 100) answers 200 with ids 100..149 (extra, boundary of the same rule).
5. Following `next_page_token` from page 1 (cursor 200, limit 50) until it is null: 6 pages, ids 201..500 once each, in order, no gap. A second traversal with a wrong `cursor` added to every request after the first, drawn by the seed from {0, 50, 400, 100000000000}, gives the same 300 ids and the same body hashes page by page.
6. Reading B: the token T' of page 2 (starts page 3) with `cursor` 0, 400, 50 added: byte-equal to T' alone (ids 301..350).
7. SDK, sync, against X: `cluster.watch(cursor=200)` yields exactly the ids 201..500, each once, in order, within 60 s of its start, then nothing for the next 3 s, and `close()` ends it without error; `cluster.watch(cursor=50)` raises `CursorExpiredError` (status 410, code `cursor_expired`) on the first `next()` and yields nothing.

Extra, observation only (not part of the pass criteria, reported as seen): a malformed `cursor` with a token (`cursor=abc`), and a token that is not valid for this listing.

Every number is read from answers, none from the SDK's own bookkeeping. A concurrent case is not part of this record, so no overlap is shown.

## Negative control

Same check, same cluster recipe, a daemon built from `2d68f36e` with `retention.patch` and `cursor-wins.patch` (`let from = cursor.unwrap_or(from);` in the page-token arm of `events.rs`): a request with both `page_token` and `cursor` starts at the cursor. Expected: step 3 fails (V0, V400, V50 differ from R in body bytes or status), on all three controllers. The control is not tuned after its result.

## Harness notes added after attempts 1 and 2 (no expectation above was changed)

Attempt 1 (assets/EDGE-009/product-attempt1) and attempt 2 (product-attempt2) did not meet the setup precondition and do not count. Causes, both of the harness: (a) the daemon commits one `machine.idle` event (id 451 in attempt 2) about 300 s after enrolment, so the head was 501 in attempt 1; the harness now tops the log up to exactly 500 shortly before the trim; (b) the housekeeping trim of this daemon (`HousekeepingTask::tick` in `daemon/src/events/mod.rs`, which proposes `WebhookCommand::Trim` when the webhook protocol is active; `trim` in `daemon/src/state/webhook.rs` sets the bound to the first event whose time is at or after the cutoff) deletes every event older than the cutoff, so with 100 events in the first batch, after the 100th event expired the first retained id was 101, not 100. The first 99 events are now made before the quiet period, so that events 1..99 are trimmed and 100 is the first retained. The checks themselves (section "Fixed before the run") ran in both attempts: 41 of 51 and 47 of 51 rows OK, the failing rows being the setup row, and the cursor 99 extra row (which asks for the retained event 100 in a log that began at 101).
