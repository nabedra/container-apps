# EDGE-009: page_token wins over cursor

Tree: branch `bl/EDGE-009` on `2d68f36e` (`backlog/1.2.2`); `git status` and `git diff` show no product file changed (only `helpers/EDGE-009/` and this note's assets are new). The release binary `~/nca123/rel/nca-2d68f36e` (sha256 starts `a7b7366b`) was **not** the daemon under test, see "The daemon under test". SDK 1.2.2 of the clone, tree sha256 (relative names and bytes of all `*.py`, sorted) `31ee10b82396c08a75596c56b6c0095ca89408a909c060ef638870366e1ea37a`; it ran in the client container of the fixture (Python 3.11). The raw requests are `http.client` and `ssl` of the standard library, TLS verified against the CA inside the key's metadata, no SDK code. Cluster `nca-bl-edge009`, subnet `172.31.235`: controllers m1 (leader), m2 (ingress) and m4, worker m3.

Expectations and the reading of the record were written before the first run: `helpers/EDGE-009/expectations.md` (the section at its end was added after attempts 1 and 2 and changes no expectation). The record is `EDGE-009` as printed by `show.py`; the pass text is what was run.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/EDGE-009/run.sh product ~/nca123/rel/mut-EDGE-009` and `... run.sh control ~/nca123/rel/mut-EDGE-009-ctl`, with `LIVE_PREFIX=nca-bl-edge009 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2`, after `~/nca123/bin/mutant helpers/EDGE-009/retention.patch ~/nca123/rel/mut-EDGE-009 2d68f36e` and `~/nca123/bin/mutant <retention.patch followed by cursor-wins.patch> ~/nca123/rel/mut-EDGE-009-ctl 2d68f36e`. About 8 minutes of cluster time each.

## Reading of the record, and what no table covers

- "Simulated cluster, 3 voters": the live cluster, whose 3 controllers are the 3 voters (`/v3/cluster/status`: `voter_ids` m1, m2, m4; leader m1). The in-process harness is not run on 1.2 (`INPROCESS.md`). The run's own rule, not a row of the README table.
- `/v2/events` is `GET /v3/events` (README row 1). The page mode and the cursor rules are in `docs/api/v2.md` section 12 and 13.1; v3.md has no events section (documentation gap, not a code defect).
- "the `page_token` T of page 2 with `limit=50` from cursor 200": T is the `next_page_token` of page 1 (`cursor=200&limit=50`, events 201..250), the token that starts page 2 (events 251..300). Reading B, also run and held to the same expectations: the token of page 2, which starts page 3 (301..350). No table covers this; both readings were written before the run.
- "events 200 to 499" through `cluster.watch(cursor=200)`: `cursor` is "events with `id > cursor`" and ids start at 1, so the events after cursor 200 are 201..500. That is 300 events, the number the record counts. No table covers this off-by-one of the record.
- "500 events" and "log trimmed below event 100": head id 500, first retained id 100 (events 1..99 gone), read from the daemon on all three controllers before and after the checks.
- "`CursorExpiredError` through the SDK": `cluster.watch(cursor=50)`; the SDK has no page-mode event list, so the page-mode expired answer is read raw (`410`, code `cursor_expired`).
- Release 1.2.3 (usage rows, prices, costs): no sentence of this record is about them; nothing was left out for that reason.

## The daemon under test

An unmodified daemon cannot be made to trim: `event_retention` is the constant 7 days (`daemon/src/lib.rs`, `NodeConfig::default`) and the leader trims on a 60 s tick; the same limit is noted in PYFT-010. So the product run used a build of `2d68f36e` with two constants changed, `retention.patch`: `event_retention` 400 s and `housekeeping_interval` 5 s (debug build, sha256 `70a9f379fe4a6678ae5c268a89933286dd51ef5e5c02910936cb765e0d9538ec`, removed afterwards). The code that answers the request (`daemon/src/api/v2/events.rs`, `events/mod.rs`, `api/pagination.rs`) is the code of `2d68f36e`. Everything below about "the product" is this build.

How the log was brought to 500 events trimmed below 100 (setup, `helpers/EDGE-009/edge009.py`, `run.sh`): events are made by deploys of apps at `scale=0` (no pod): 5 new apps, then one changed `env` value per step, 1 event per step in every one of the 491 steps of the counted run (91 + 351 + 49; no step reported another number). 99 events (head 99) were made in 6 s, then 90 s of quiet, then 351 more (head 450), then at 340 s after the 99th event the log was topped up to exactly 500 (the daemon itself commits one `machine.idle` event, id 451, about 300 s after enrolment; 49 steps added 452..500). The housekeeping tick deletes every event older than 400 s (`HousekeepingTask::tick` in `daemon/src/events/mod.rs`, `WebhookCommand::Trim`, `trim` in `daemon/src/state/webhook.rs`), so events 1..99 were deleted in the seconds after 400 s (first retained id on the three controllers 1, 3, 7, 9, 100) and event 100 (committed 308 s before the checks) stayed, with 91 s left before event 100 itself would be trimmed. The checks started 1 s after the floor reached 100 and took 10 s.

## Attempts

Attempts 1 and 2 (`assets/EDGE-009/product-attempt1`, `product-attempt2`) did not meet the setup precondition (head 500, first retained 100) and are not the counted run; the cause was in the harness both times, and the checks of the record were identical in the three:
- Attempt 1: head 501 (the `machine.idle` event came after the harness had stopped at 500) and first retained 101 (100 events had been made in the first batch, and the trim deletes event 100 when it is older than the cutoff). 41 of 51 rows OK; the 10 FAIL rows were the setup row and rows that depend on 500 and 100 (the traversal and the watch read 301 events, the cursor 99 row asked for event 100).
- Attempt 2: head 500 after the top-up, first retained 101. 47 of 51 rows OK; the 4 FAIL rows were the setup row and the cursor 99 row on 3 controllers. In both, every byte comparison (step 3) was OK.
- Attempt 3 is the counted run: 99 events in the first batch, top-up to 500. Loads (`uptime`, 1/5/15 min): attempt 1 start 11.63 9.09 5.83, end 5.21 7.07 6.35; attempt 2 start 3.36 5.42 5.83, end 1.84 3.00 4.53; counted run start 3.83 3.24 4.46, end 0.17 1.12 2.98; control start 0.08 0.87 2.73, end 0.14 0.48 1.83. Free on C: 55 to 58 GB. Nothing else was rerun.

## Sentences of the record (counted run, `assets/EDGE-009/product/`, 51 of 51 rows OK)

Order of controllers drawn by seed 20261220: m2, m1 (leader), m4; the order of the three cursor variants and the wrong cursors of the traversals are in `client/test.log`.

1. "page_token T of page 2 ... requests with T plus cursor 0, plus cursor 400 and plus cursor 50 (trimmed) are byte-equal, apart from `request_id`, to the request with T alone": observed true on m2, m1 and m4. T alone answered 200 with ids 251..300, body 12,034 bytes, sha256 starting `751bd681fa0a`, the same on all three controllers; T plus cursor 400, 0 and 50 each answered 200 with the same status, the same body bytes (12,034 bytes, same sha256) and the same response headers apart from `Date` and `X-Request-Id`: 9 of 9. T alone requested again after the three variants gave the same bytes (3 of 3). The page body has no `request_id` member, so the bytes are equal as they are. Reading B (token of page 2, ids 301..350, sha `7ea1629f07e1`): plus cursor 0, 400 and 50 also equal, 9 of 9.
2. "none is an expired-cursor answer": observed true. The 9 answers of sentence 1 are all `200` with items (no `410`, no code `cursor_expired`); the same for the 9 of reading B.
3. "a `cursor` before, after, or older than the kept event log does not change the page" and "whatever its value": observed true for the values asked. Cursors 0 (older than the log), 50 (trimmed), 400 (after the page, inside the log) changed nothing. Two traversals from cursor 200 with `limit=50`, the second adding to every request after the first a cursor drawn by the seed from 0, 50, 400 and 100000000000 (6 draws per controller, in the log): the same 6 pages with the same body hash page by page on each controller (3 of 3). Not true for a value that is not a number, see "Extra observations".
4. "cursor 50 alone is an expired-cursor answer": observed true. `GET /v3/events?cursor=50&limit=50` answered `410` with code `cursor_expired` and no items on m2, m1 and m4 (3 of 3). Through the SDK, `cluster.watch(cursor=50)` raised `CursorExpiredError` (status 410, code `cursor_expired`) on the first `next()` with no event yielded, on all three (3 of 3). Also (extra): cursor 99 alone answered 200 with ids 100..149, the boundary of the rule (the first retained event is 100).
5. "Following `next_page_token` from a page started at a cursor returns every later event once, in order": observed true. From cursor 200 with `limit=50` on each controller: 6 pages, 300 ids, 201..500 consecutive, none twice (3 of 3).
6. "Reading from cursor 200 through `cluster.watch(cursor=200)` yields events 200 to 499 once each, in order": observed true under the reading above (ids 201..500, 300 events). On each controller the watch yielded exactly the ids 201..500 in order, 300 events 0.01 s after the call, 0 more in the following 3 s, and `close()` ended it with no error (3 of 3).
7. Setup of the record, "3 voters, 500 events, log trimmed below 100": `voter_ids` 3; head 500 and first retained 100 on m1, m2 and m4 before the checks and again after them (unchanged).
8. "Negative control: a build where `cursor` wins fails the byte comparison": observed true, see below.
9. "Evidence: commit hash, the exact commands, and the local run log": above and `assets/EDGE-009/product/driver.log`, `client/*.log`.

## Negative control

`cursor-wins.patch` (one line in the page-token arm of `daemon/src/api/v2/events.rs`: `let from = cursor.unwrap_or(from);`), built on top of `retention.patch` (debug build, sha256 `062b5ce84b54bf10fd016f241febe8cbf5cd38dc8b536f5f14c620b00facf485`, removed afterwards), same recipe and same check on a new cluster (`assets/EDGE-009/control/`): exit 1, 30 of 51 rows OK, 21 FAIL:
- The byte comparison fails 9 of 9: T plus cursor 400 answered 200 with ids 401..450 (body sha `adbcbff2032e`, T alone `8527c6668893`); T plus cursor 0 and T plus cursor 50 answered `400 invalid` (170 bytes, sha `e24355a3dfb6`) instead of the page, on all three controllers. (The daemon turns an expired cursor in the page-token arm into `invalid` on the page token; none of the three is a `410`.) Example: `FAIL m2 3 T plus cursor 400 equals T alone: status 200 (T alone 200), body 12034 bytes sha adbcbff2032e (T alone 12034, 8527c6668893), headers equal True, ids 401..450 (50)`.
- The traversal with a wrong cursor on every page fails 3 of 3 (for example `m2 ... 3 pages, ids 201..450 (100) NOT CONSECUTIVE`; on m1 and m4 it ends after 2 pages); reading B fails 9 of 9.
- The rows that do not depend on the rule stay OK in the control: T alone twice equal (3), cursor 50 alone `410` (3), the plain traversal (3), the two SDK watches (6), the setup rows (head 500, first retained 100; 3 voters). The control did not change the setup.

## Extra observations (not graded)

- `GET ...&page_token=T&cursor=abc` (a cursor that is not a number) answered `400 invalid` on all three controllers, not a page: `daemon/src/api/v2/events.rs` lines 110-114 parse and refuse the `cursor` before the page token is looked at. The record's "whatever its value" speaks of a cursor before, after or older than the log; a malformed one is refused, not ignored. Whether this is wanted is for the record's owner.
- A page token that does not verify (`pc1.not-a-token`) with `cursor=200` answered `400 invalid` on all three controllers (not a page from the cursor).
- The page token T is the same string on m1, m2 and m4 (same length and hash in the log), and the same pages came from each controller.
- A first diagnostic row of the test (`dump first retained on m1: status 410`) asks for events after cursor 98 of a log that starts at 100; it is the expired answer and not a failure.

## Not covered

- The daemon is a debug build with `event_retention` 400 s and `housekeeping_interval` 5 s; the release binary was not used for the counted run, because it cannot trim. Only the constants differ; the time between a trim and the checks was 1 s.
- No in-process cluster, no seeds beyond the one that orders the controllers and the variants; one run of each.
- A token from one controller read on another was not tried; every sequence stays on the controller that issued its token. The worker m3 was not asked.
- The SDK has no page-mode event list, so "T plus cursor" is raw HTTP; the SDK is exercised through `watch` only.
- No concurrent case: the record names none.

## Product defects

None found. The documentation gap is that `docs/api/v3.md` has no section for `GET /v3/events`, page mode and the cursor rule.

## Verdict

PASS, with a reading. 51 of 51 rows on a live cluster of three voters with 500 events and the log trimmed below event 100, in place of the simulated one. The request with the page token alone and the requests with the token plus cursor 0, 400 and 50 gave the same status, body bytes and headers apart from `Date` and `X-Request-Id`, 9 of 9 through the three controllers, under both readings of "page 2"; none was an expired-cursor answer. Cursor 50 alone answered `410 cursor_expired` and `cluster.watch(cursor=50)` raised `CursorExpiredError`. Following `next_page_token` from cursor 200 gave every later event once, in order, also with a wrong cursor added to every page. The control where `cursor` wins fails the byte comparison 9 of 9.

Named: the release daemon keeps events for 7 days by a constant, so its log cannot be trimmed in a test. The counted run used a debug build of the same commit with two constants changed, the retention to 400 s and its pass to 5 s; the patch is beside the check and the code that answers the request is unchanged. Two earlier tries missed the setup (the first kept event was 101) and are kept apart; no row of them is counted.

Reading: a cursor is the id of the last event seen, so `cluster.watch(cursor=200)` yields events 201 to 500, the 300 events after it, where the record numbers them 200 to 499.

Seen and not judged: a cursor that is not a number is refused with `invalid` also beside a valid page token.
