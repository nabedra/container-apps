# EDGE-008 expectations (written before the first run)

Record: "Out-of-range pagination parameters handled". Product binary `~/nca123/rel/nca-2d68f36e` (sha256 starts `a7b7366b`).

## Reading (written down before the run)

| The record says | Read as | Source |
|---|---|---|
| "Simulated cluster, 3 voters" | the live cluster of 4 Docker machines: controllers m1, m2, m4 (3 voters) and worker m3. Every request is sent through each of the three controllers, one after the other, with the leader named | `~/nca123/briefs/INPROCESS.md` |
| `/v2` list endpoints | `/v3/apps`, `/v3/machines`, `/v3/events`, `/v3/apps/{id}/history`, `/v3/tokens` | README table, first row |
| `apps.list()`, `machines.list()`, `apps.history()`, `tokens.list()` | the same SDK calls exist on 1.2.2 | `sdk/python/src/nabedra_container_apps/` |
| "the event list" | `GET /v3/events` in page mode (no `follow`). The SDK has no call that lists events (only `watch`), so this route is read raw (what `nca events --limit` calls) | `docs/api/v3.md`, `_events` of the SDK |
| "answers `invalid`" | HTTP `400` with the error body `{"error": {"code": "invalid", ...}}` | `docs/api/v2.md` section 5 |
| "a token from a second cluster" | a token that a second, separate cluster (two machines, own `nca init`) issued for the same route, with the same query, for an app of the same id | not in any table |
| "2,100 events and 150 apps" | 150 apps `e8-000`..`e8-149` at `scale=0` and 2,100 events in the event log (counted by paging at the start of the check) | the record |

Not covered by the reading tables, and what I do about it: (1) the record's first sentence of the pass criteria says "simulated cluster with 2,100 events"; on a live cluster the log also holds the 8 machine events of the enrolment and the events of my own set-up, so the 2,100 are the total of the log, not "2,100 caused by 150 apps". (2) No table says how an event is caused without pods: `scale=0` apps cost one `app.created` each and one `app.updated` for each redeploy that changes them (seen in a pilot: 3 apps, 3 created, 3 updated). (3) The record does not say which caller; the admin key is used throughout, and a read key only in the rows marked "extra".

## What is left out

Nothing of the record is about `usage.query`, `usage.costs`, prices or price sheets. The `usage` list route is therefore not part of the required rows; it is only looked at in the "extra" rows for `limit` values.

## Fixed before the run

- Required routes (R5): `GET /v3/apps`, `/v3/machines`, `/v3/events`, `/v3/apps/e8-000/history`, `/v3/tokens`. Extra routes (X): every other list route that answers 200 with `items`: `/v3/secrets`, `/v3/jobs`, `/v3/runs`, `/v3/webhooks`, `/v3/certificates`, `/v3/volumes`, `/v3/apps/{id}/pods`, `/v3/apps/{id}/sources`, `/v3/machines/{id}/pods`, `/v3/webhooks/{name}/deliveries`, `/v3/usage`. Extra routes are judged by the same expectations where they have enough items; the others only for `limit` values.
- Controllers: m1 (leader at the start, read from `GET /v3/cluster/status`), m2, m4. A request is `GET https://<ip>:7400<path>` with `Authorization: Bearer <admin key>` and the cluster CA of the key as the only trust anchor. The key is read in memory and never logged.
- A page token "of a list" is the token of the first page of that list with `limit=1` and the same query.
- Expected answer for every refused input: status `400`, `error.code == "invalid"`. An answer with a status of 500 or above, a closed connection without an answer, or any `200` for a refused input is a failure of the expectation.

## Expectations

E1. On `/v3/events` with at least 2,100 events: `limit=1001` and `limit=5000` (and `4294967296` and `99999999999999999999`) each answer 200 with exactly 1,000 items and a non-null `next_page_token`; `limit=1000` the same; the page of that token holds the next items (ids continue, no repeat). On every controller.
E2. For each of R5: `limit=1` answers 200 with exactly 1 item and a non-null `next_page_token`. (apps 150, machines 4, events 2,100, history of `e8-000` 14, tokens at least 4.)
E3. For each of R5: `limit` of `0`, `-1`, `1.5`, `abc` answers `invalid` (400) and has no `items`. Extra values (also expected `invalid`, listed separately): empty, `1e3`, `0x10`, `1.0`, `-0`, `1,5`, `NaN`, `inf`, `00`, a unicode digit, `1 `.
E4. Tokens that must be refused with `invalid` on each of R5: (a) the first-page token of each of the other four routes of R5 (20 ordered pairs, among them the apps token on machines); (b) the token of the route itself with one byte of the decoded payload flipped (XOR 1) at every position, and with every character of the text replaced by another character of the base64url alphabet (every position); (c) the token cut to every length from 0 to length-1; (d) 40 random tokens from the seed 8008 (random bytes in the form `pc1.` + base64url, random base64url without the prefix, random text, random bytes percent-encoded) and 12 fixed odd strings (`pc1.`, `pc1`, `null`, `0`, a 2,000-character string, a token with spaces, an `&`, an encoded NUL ...); (e) the token of the same route that cluster B issued (same query; for history an app `e8-000` of B with 2 revisions); (f) a token of the same route taken with another query (events `types=app.created` token used with `types=app.updated`, with no `types`, and the reverse; machines `state=active`; apps `label=grp=a` against `label=grp=b`; history of `e8-001` used on `e8-000` and the reverse). More variants of (f), fixed before the run: events `types=app.created` token with `types=app.created,app.updated`; the `types=app.updated` token with `types=app.created`; the unfiltered events token with `types=app.created` and with `cursor=5`; machines `state=active` token with `state=joining`, and the unfiltered one with `state=active`; the unfiltered apps token with `label=grp=a`. For each such query the token issued with the same query is first used with it (answer 200, the second item of that filtered list). The fixed odd strings are 17, not 12.
E4 note, fixed before the run: a replaced character whose lenient base64 decoding gives the same payload bytes as the original token (only possible in the unused low bits of the last character) is the same token in another spelling; for it the answer may be `400 invalid` or `200` with a page equal to the page of the original token, and anything else fails. Every other replacement must be `400 invalid`.
E5. Never a wrong page: for every refused token in E4 the answer is `400` and no `items`; a token that is valid (the first-page token of the route itself) answers 200 and the pages of `limit=7` joined are exactly the items of the list read with `limit=1000` (same ids, same order, no repeat), for apps, machines, history, tokens and events.
E6. No answer of the whole run has a status of 500 or more, and no request ends without an answer. After the run all four machines are active, the leader and the voters are as before, and `NRestarts` of the unit `nca` is 0 on every machine.
E7. Through each of the three controllers E1 to E5 hold the same way (the whole battery is run three times).
E8. SDK (`sdk/python`, host, against m1): `apps.list()` returns 150 apps equal to the raw ids; `machines.list()` 4; `apps.history("e8-000")` 14; `tokens.list()` equal to the raw ids; `apps.history("e8-000", limit=1)` 1; `limit=0` and `limit=-1` raise `ValidationError` before a request is sent. The list requests of `apps.list()` are 2 (page 100: 100 and 50 apps); the client's first call of its life also sends `GET /v3/info`, which is not a list request and is listed apart. This is the record's first sentence "the SDK's `list()` methods follow the pages themselves"; it has no number in the criteria.

Withdrawn before the counted run, said openly: I first listed `cursor=5` as an "other filter" of the events list. The pilot of the harness (not counted) showed that the daemon answers a request with a page token from the token alone and ignores `cursor` (`daemon/src/api/v2/events.rs`, comment "EDGE-009": "The token is bound to the listing (scope, types, caller), not to the request's `cursor`"). `cursor` is a start position, not a filter, so that one row is observed and not judged; the row is in the log with its answer.

Extra, observed and not judged (written down): a token of the admin key used with a read key (documented as bound to the caller); a token issued through m1 used through m2 and m4; `limit` given twice; `page_token` given twice.

## Negative control

`limit-zero-is-default.patch` changes `page_request` in `daemon/src/api/http.rs` so that `limit=0` becomes the default page size (100) instead of `invalid`. Built with `~/nca123/bin/mutant ... ~/nca123/rel/mut-EDGE-008 2d68f36e`. The same `check.py` on a fresh cluster with that binary is expected to fail E3 for `0` on every route and every controller (status 200 with the default page instead of 400), and nothing else.

## Rerun

    export LIVE_PREFIX=nca-bl-edge008 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t
    cd ~/nca123/t
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-008/limit-zero-is-default.patch ~/nca123/rel/mut-EDGE-008 2d68f36e
    bash docs/testing/1.2.2-backlog/helpers/EDGE-008/run.sh product ~/nca123/rel/nca-2d68f36e
    bash docs/testing/1.2.2-backlog/helpers/EDGE-008/run.sh control ~/nca123/rel/mut-EDGE-008
