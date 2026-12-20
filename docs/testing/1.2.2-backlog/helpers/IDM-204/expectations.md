# IDM-204 expectations (written before the counted run)

Product: `2d68f36e` (`daemon/src` and `sdk/python/src` of this branch are identical to it), binary `~/nca123/rel/nca-2d68f36e`.
Before this file I ran three probes of the cluster by hand (`.run/IDM-204-pilot1..3`, not kept: one admin key and one invitation
issued, probed, confirmed, revoked; a made-up identity enrolled and removed; a real worker joined and left twice) to learn the
statuses and the cost of a join. Nothing below was changed after the counted run started.

## Reading of the record on 1.2.2 (what the README table covers, and what it does not)

| The record says | Read as | Source |
|---|---|---|
| `tokens.create` or `machines.invite` | `tokens.create(scope="admin")` issues an API key, `machines.invite(role="worker", max_uses=...)` a join token. Both are an issue request and a confirm request. "A token" is either kind, and each count of the record is run for both | README table (SEC-004, PYCOR-032), `sdk/python/src/.../_tokens.py::issue` |
| "refused on every admin route" | every route of the table in `daemon/src/api/v2/mod.rs` except `/v3/info`, `/v3/join`, `/v3/local/*` (socket only) and `/v3/usage`, `/v3/usage:costs`, `/v3/prices` (left out: release 1.2.3 replaces usage rows, prices and costs): 59 probes (`rawlib.py::PROBES`). A write carries a body or an id the route refuses, so an accepted key changes nothing. "Refused as invalid" is `401 unauthenticated`. An active join token on an admin route is `403 forbidden` (scope gate), so 401 against 403 separates an inactive token from an active one | `api/v2/mod.rs`, `auth/keys.rs::verify_v2_bearer`; pilot |
| "refused on enrolment" | `POST /v3/join` with the join token as bearer, a fresh install ID, a fresh CSR and a made-up machine description (as COR-025 did). It applies to join tokens only; an API key is not an enrolment credential, so there the admin routes are the whole test. An accepted enrolment is removed at once with `DELETE /v3/machines/{id}` | COR-025 `fixtures.py` |
| "tokens.list() shows it revoked once" | NOT covered by any table. 1.2.2 revokes by deleting the row (`state/tokens.rs::revoke_token`), `GET /v3/tokens` lists active tokens only, so a revoked token is absent from the list. "Revoked once" is read as: exactly 1 `token.revoked` audit line across the journals of the 3 controllers, the row absent from the state database of all 3, and the list without it | `state/tokens.rs`, `api/v2/tokens.rs::revoke` |
| "tokens.list() shows one token" (retries) | the list does not show an unconfirmed token (PYFT-013 reading). It shows no entry for the issuance before the confirm and exactly one entry after it | PYFT-013 |
| "in-process 3-controller cluster, 20 seeds, fake runtime" | the live cluster with 3 controllers (m1, m2, m4) instead (`INPROCESS.md`); all 20 seeds, every count of the record kept. No pod is needed | |
| "response dropped before the client confirms" | the SDK call goes through a recording TLS proxy that forwards to a controller with the admin key and hangs up the client connection instead of relaying each answer of an issue request. The SDK retries 5 times (one Idempotency-Key), then raises `TransportError` with 0 confirm requests; the proxy holds the daemon's answer, which is the "server-side captured value" | PYCOR-032, PYFT-013 |
| "a retry that reuses the original idempotency key" | raw HTTPS requests with the same `Idempotency-Key` header (the SDK makes its own key and offers no way to give one) | |
| "a worker enrolled earlier with it is still active" | a real worker: machine m5 (installed, idle) runs `nca join` with the token, is listed `active`, the token is revoked, then m5 runs `nca machine leave` | pilot |
| 24-hour retention window | only minutes are run; the end of the window is not observed (the clock is not changed) | |
| `usage.query`, `usage.costs`, prices | no sentence of this record is about them | |

Notation: C(x) is a controller chosen by the seed's `random.Random(seed)` among the leader and the two followers, for every call
(the leader is read from `cluster status` at the start and logged). A "probe round" is the 59 probes on one controller. "Settled"
is: the state rows of the 3 controllers equal, polled every 0.2 s for at most 5 s. Equal rows means every column of the `token` row
of `state.db` (`sqlite3 -readonly` inside each controller), the hash column and the sealed-answer column compared by their sha256
only. Values, keys and bootstraps stay in memory; logs hold the first 10 hex characters of a sha256 of an ID.

## Counted run: 20 seeds (1..20), seeds in parallel 4 at a time, each seed:

### (1) 10 tokens of each kind, response dropped, then confirmed (kind `key` and kind `join`, i = 0..9: 400 tokens in all)
- 1.1 The SDK call through the dropping proxy raises exactly `TransportError`; the proxy saw 5 or 6 issue requests (5
  attempts, plus the one immediate resend on a new connection that the SDK does not count, `_transport.py:727`; "5" in the first
  draft, changed after the shakedown below) with one Idempotency-Key, all answered 201 by the daemon with one body hash, and 0
  requests to `/v3/tokens/{id}:confirm`.
- 1.2 The captured value (and for a join token the bootstrap) is in no part of the exception (`str`, `repr`, `args`).
- 1.3 `tokens.list()` on each of the 3 controllers has 0 entries with the ID; the row is `inactive` on all 3 (settled).
- 1.4 Probe round with the captured value on C(x): 59 of 59 answer 401. For a join token also: enrolment answers 401 and no machine at the made-up
  address of that attempt is listed afterwards.
- 1.5 One `POST /v3/tokens/{id}:confirm` (admin key of the proxy, new Idempotency-Key, C(x)) answers 200 with `active: true`.
- 1.6 After that confirm, within 5 s on each of the 3 controllers, `GET /v3/cluster/status` with the value answers 200 (key) or 403
  (join); a probe round on C(x): key 0 of 59 answer 401 or 403; join 59 of 59 answer 403. For a join token, enrolment answers 200
  (then the made-up machine is removed: `removed: true`).
- 1.7 Snapshot S0 (settled): the row on each of the 3 controllers and the list entry on each of the 3 controllers. Then 3 more
  confirms: each 200 with `active: true`. Snapshot S1. S1 equals S0 in every part (the list entry compared as a whole), and the 3
  rows are equal to each other. The audit lines are read once per seed after all its tokens are done (journals of the 3
  controllers): each ID has exactly 1 `token.created` and exactly 1 `token.confirmed` line, so the 3 repeated confirms wrote
  nothing.

### (2) Retries of one issuance (kind `key` and kind `join`)
- 2.1 The original request and 3 retries with the same Idempotency-Key, each sent to C(x) (chosen per request): 4 of 4 answer 201
  with a body of one sha256 (so one ID and one value) and the same headers except `X-Request-Id`.
- 2.2 Before the confirm: the value is refused (probe round on C(x): 59 of 59 401; join: enrolment 401); `tokens.list()` on the
  3 controllers has 0 entries with the ID; the row is `inactive`; exactly 1 `token.created` line for the ID.
- 2.3 After one confirm: `tokens.list()` on each of the 3 controllers has exactly 1 entry with the ID; the value is accepted
  (key: status 200; join: 403 and enrolment 200, machine removed).
- 2.4 The same request with a new key: 201, an ID and a value different from the first; refused before its confirm
  (`cluster/status` 401); after its confirm `tokens.list()` on each controller has exactly 2 entries, one per ID; 1 `token.created`
  line for each ID.
- 2.5 Protection: the same key sent with a second admin key gets no copy of the original: neither the original value nor the
  original ID is in its body (the first draft guessed 201 or 403 for the status; the shakedown showed 409, so the status is only
  logged); after the confirm the same key sent by the original caller still answers 201 with the
  same body sha256 (the sealed original, for that caller only).
- 2.6 Once per seed, after both parts, the values of that seed (all captured values and join bearers) are in no line of the 3
  journals of the seed's time span and not in the body of `GET /v3/backup`.

### (3) Revocation (per seed 4 cases, order chosen by the seed: key-sequential, key-concurrent, join-sequential, join-concurrent)
- 3.1 The token is issued by the SDK (`tokens.create(scope="admin")` / `machines.invite(role="worker", max_uses=2)`), and works:
  key `cluster/status` 200, join 403. For a join token m5 runs `nca join` (exit 0) and the machine is `active` on the 3
  controllers within 30 s.
- 3.2 Sequential: 3 `tokens.revoke(id)` calls, one after the other, each on a controller chosen by the seed: 3 of 3 return
  without an exception. Concurrent: 5 `Cluster` clients (threads released by one barrier, spread over the 3 controllers) call
  `tokens.revoke(id)`: 5 of 5 return without an exception, and their [sent, answered] windows (monotonic clock) have a common
  instant (max of the starts < min of the ends); the windows are logged.
- 3.3 After the calls, `tokens.list()` on each of the 3 controllers has 0 entries with the ID; the row is absent from `state.db`
  on all 3; across the 3 journals exactly 1 `token.revoked` line for the ID (and 1 `token.created`, 1 `token.confirmed`).
- 3.4 Refused within 5 s: on each of the 3 controllers the first request with the value after the first answer of a revoke is
  answered 401 and the elapsed time between that first answer and the 401 is at most 5.0 s (first request immediately, then every
  0.1 s); then a probe round on C(x): 59 of 59 401; join: enrolment 401 (the token has 1 use left, so the refusal is the
  revocation).
- 3.5 Join cases: the worker is `active` on the 3 controllers right after the calls and again 15 s later; then `nca machine leave`
  on m5 exits 0 and the machine is gone from the list.

### Cleanup observation (not in the PASS text), once at the end
- X1 For each seed and kind one extra issuance is made and never confirmed (40 in all); run on the product only (in the control the
  token is active at creation and is never collected). 6 minutes after the last one, the row is
  absent from `state.db` on all 3 controllers, and the same request with the same key answers 409 `conflict` (the token no longer
  exists), nothing else listed.

### Summary expectations
- S1 Every expectation above held for the 20 seeds: 0 failures. The machine list at the end is the 4 enrolled machines, all `active`.

## Negative control
The build `mut-IDM-204` of `2d68f36e` with `helpers/IDM-204/activate-at-creation.patch` (the issuance writes the row `Active` instead of
`Inactive`, `api/v2/tokens.rs:244`: no confirm step). The same check, the same 20 seeds. It must fail (1): 1.3 (row `inactive`), 1.4
(59 of 59 401) and 1.5/1.6 as written; the lines that show it are quoted in the note.

## Shakedown (before the counted run)
The harness ran once on one extra seed (99) of the product, not counted, to find faults of the harness. Two expectation texts that
were my guesses about the SDK and the daemon, not words of the record, did not hold and were changed before the counted run:
1.1 (6 issue requests per dropped call, not 5: the SDK resends once on a new connection without counting it) and 2.5 (the other
caller's answer is 409, not 201 or 403). Both are marked in their lines above. No expectation about the product's
behaviour on a sentence of the record was changed after seeing a result. Everything else held on seed 99 (see the note).
