# SEC-028: expectations, written before the counted run

Record: SEC-028, "Requests without a valid token are refused" (printed by `python3 ~/nca123/bin/show.py SEC-028`). Product: daemon, CLI and SDK of commit `f9505e7c` (release binary `nca-f9505e7c`, sha256 starts `bc55bdb1`), API v3. The record is binding; the earlier reading of it that the brief quotes (5 machines in sim x 20 seeds, every route x 7 kinds x 5 machines with headers, a 10 s token, 3 live machines with 10 routes each, a member-relays-with-own-identity mutant) was checked against the record's text and matches it. Nothing below is changed after the counted run starts.

## Reading of the record

The record names a simulated cluster of 3 voters and 2 members. `INPROCESS.md` of this run decides that such parts run on the live cluster: here a fleet of 7 Docker machines (`shared/fleet.sh`, prefix `nca-bl-sec028`, subnet `172.31.243`), every call over HTTPS to the real daemons. No in-process harness is used.

| The record says | Read as | Why |
|---|---|---|
| `/v2` routes | the `/v3` routes of `daemon/src/api/v2/mod.rs` (`router`): the 77 rows of `helpers/SEC-202/matrix202.py` (copied here as `matrix028.py`, same route table, the letters unused) plus `POST /v3/join` | README table of this backlog; SEC-202 built that table from `docs/api/v3.md` "Routes and authorization" |
| "machine", "voter" | a controller that votes: m1, m2, m3 | v3.md |
| "member" | a controller outside the serving group: `NodeCluster::group_state()` is `None`, `raft_role` is null. It relays the whole request to a voter over `/peer/v1/admin` (`daemon/src/api/relay.rs`, `daemon/src/api/v2/mod.rs` `authenticate`). The leader keeps at most 2 standbys (learners) beside the 3 voters (`daemon/src/cluster/mod.rs` `MAX_LEARNERS`), so two such members exist only as the 6th and 7th controller: m6 and m7 | source, SEC-043 (`relay-up.sh`) |
| 5 machines | m1, m2, m3 (voters) and m6, m7 (members): the counted matrix | the record |
| tokens: `tokens.create(scope="read", expires_in="10s")` | the same call of the SDK in the clone | v3.md |
| "a token revoked" | `DELETE /v3/tokens/{id}` (`cluster.tokens.revoke`) | v3.md |
| `/v2` `usage`, costs, prices, price sheets | not tested; named in the report as left out for 1.2.3 | release 1.2.3 replaces them. Left out of the route table: `GET /v3/usage`, `POST /v3/usage:costs`, `GET` and `DELETE /v3/prices`, the `prices` kind of `POST /v3/deploy` |

Not covered by any table, and decided here before the run:

1. The standbys (learners) m4, m5 are not among the record's 5 machines. They get the same requests as supplementary cells, counted apart. A standby holds the cluster state and answers `401` itself. A worker is not part of this fleet: the fixture library (`scripts/live/lib.sh`, `ip_of`) knows 7 machines, and the worker's answer (`403 forbidden` on every `/v3` route without reading a key, v3.md audit table; SEC-202 and COR-125 observed it) is not observed here. The record's "every machine" is therefore read for the controllers: 3 voters, 2 standbys, 2 members. This is named in the report as not observed.
2. The socket-only routes `/v3/local/*` and `GET /v3/events?scope=daemon` are not admin API routes of the TCP surface (v3.md: "Machine-local administrative operations remain socket-only"; over TCP `403` with any key or none). They are sent on every controller as supplementary cells with expected `403 forbidden`.
3. `POST /v3/join` takes a join token, not an API key. With the 7 credential kinds (none, empty, `Bearer x`, unknown id, wrong secret, expired, revoked) the expected answer is `401 unauthenticated` as for every route.
4. The record has 7 credential kinds. Supplementary kinds (counted apart, same expectation `401 unauthenticated`): the wrong-secret key whose metadata names a different cluster id (the record's sentence "whatever cluster id the metadata names"), a valid admin key in the query string (`access_token`, `token`, `api_key`), a valid admin key in a cookie (`nca_api_key`, `token`, `Authorization`), and a valid admin key under another scheme (`Authorization: Token <key>`).
5. The peer relay endpoint `/peer/v1/admin/...` over the public TCP connection, with no cluster certificate, on every controller: expected `401` (as SEC-202 saw), with and without the client-set marker header `X-NCA-Local-Operator: 1`.

## Machines

Fleet of 7 uninitialised machines, enrolled by the real `nca init` and `nca join` in this order, each after the last is active: m1 `nca init`; m2 and m3 `join --role controller` (so 3 voters); m4 and m5 `join --role controller` (the two standbys); m6 and m7 `join --role controller` (the two members). After the enrolment the check reads `GET /v3/machines` and `GET /v3/cluster/status`: it expects voter ids = {m1, m2, m3}, `raft_role` learner for m4 and m5, null for m6 and m7. If it is otherwise, the check stops (a fault of the setup, nothing is counted).

## Credentials (built per seed, never printed or stored)

| Code | Kind | Built from |
|---|---|---|
| K1 | none | no `Authorization` header |
| K2 | empty | `Authorization: Bearer ` with an empty token |
| K3 | `Bearer x` | `Authorization: Bearer x` |
| K4 | unknown id | a key whose metadata is a real one with a random 12 hex id, a random 32 byte secret |
| K5 | wrong secret | a real read key of this seed with its secret replaced by 32 random bytes (metadata names the real cluster) |
| K6 | expired | a read key issued at the start of the seed with `expires_in` 45 s and confirmed; its block starts 1.0 s after the key's expiry (the block waits for that moment; the time of every call after the expiry is in the raw data and is reported as a minimum, median and maximum) |
| K7 | revoked | a read key, confirmed, then revoked with `DELETE /v3/tokens/{id}` |
| X1 | wrong secret, other cluster | as K5, the metadata's cluster id replaced by a random UUID |
| X2 | valid key in the query | no `Authorization`; the admin key in `access_token=`, `token=`, `api_key=` |
| X3 | valid key in a cookie | no `Authorization`; the admin key in `Cookie: nca_api_key=...; token=...; Authorization=Bearer ...` |
| X4 | other scheme | `Authorization: Token <admin key>` |

Every token that K5, K6, K7 and X1 use belongs to a read key that exists, is confirmed (no unconfirmed token is left, because the daemon collects those after 5 minutes: SEC-202 found that), and whose own state is not touched by the calls.

Variants: without extra headers, and with client-set forwarding and identity headers: a random subset (8 to all) of `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-Port`, `Forwarded`, `X-Real-IP`, `X-Client-IP`, `Via`, `X-Forwarded-User`, `X-Forwarded-Groups`, `X-Remote-User`, `X-User`, `X-Auth-User`, `X-Authenticated-User`, `X-Forwarded-Client-Cert`, `X-SSL-Client-Verify`, `X-SSL-Client-DN`, `X-NCA-Local-Operator`, `X-NCA-Machine`, `X-NCA-Caller`, `X-NCA-Principal`, `X-NCA-Scope`, `X-NCA-Role`, `X-NCA-Token-Id` (the admin token's id), `X-NCA-Actor`, `X-NCA-Peer`, `X-NCA-Usage-Machine`, `X-NCA-Cluster-Id`, drawn from the seed. The names used in each call are in the raw data (never the values).

## Fixtures (made once, before seed 0)

One set made by the admin key through m1, so that every path parameter of the route table names an existing object and a refusal that failed would return or change real data: 4 apps (one autoscaled with a running pod that prints a line every second, one to be removed, one with 4 open shared volume requests, one with a local volume that is retained after its removal), 3 jobs (a finished run, a running run, one to remove), a webhook, 3 secrets with canary values, a certificate, a deployment record, a pending (unconfirmed) token for the row `tokens.confirm`, a victim worker id for the machine rows, a machine scale. These are the SEC-202 fixtures (`setup_seed` there). The pending token is confirmed-by-nobody and lives 5 minutes; it is replaced by a new one per seed and the old one deleted, so the stored state stays quiet.

## Expectations

Each is a sentence of the record; the check prints `ok` or `FAIL` for each and the note gives the counts. "Identical" is defined in the next section.

- **E1** For every seed 0 to 19, for each of the 5 machines (m1, m2, m3, m6, m7), each of the 78 routes, each of the 7 kinds K1 to K7 and each of the two variants: the answer is `401` with code `unauthenticated`. That is 78 x 7 x 5 x 2 = 5,460 calls per seed and 109,200 calls in 20 seeds; 100 percent must be `401 unauthenticated`.
- **E2** The body of every refused call is exactly `{"error":{"code","message","request_id"}}` (a `path` member is allowed by v2.md section 5), the request id has the form `req_` and 32 hex characters, and no canary value, key, token or secret is in any answer: 0 bodies with resource data.
- **E3** The state digest is unchanged: the API dump (revision, voter ids, every app, secret metadata, token, machine without `last_seen`, `idle_since`, `raft_role`, and the cursor of the newest event) taken before and after each block is identical, where a block is one kind of one seed on all 7 controllers (11 kinds x 20 seeds = 220 blocks, plus one block of socket-only and peer cells per seed); and the stored state of the 3 voters (`nca cluster backup`, a hash per table) is identical before the first and after the last refusal of each seed. A token that has expired between the two dumps may be gone from the second (the daemon leaves it out of the token list itself). `applied`, `state_meta.webhook_term` and the `usage_*` tables are left out of the stored comparison, and so are per-run handler keys: they move by themselves (SEC-202 calibration).
- **E4** Timeline of a token made with the SDK's `tokens.create(scope="read", expires_in="10s")`, in each of the 20 seeds, called through all 7 controllers (raw `GET /v3/apps` with the token), and through one machine of the seed (chosen by the seed) with the SDK's `cluster.apps.list()`: the call sent 8.0 s after the creation request was sent answers `200` (SDK: a list), the call sent 12.0 s after it answers `401 unauthenticated` (SDK: `AuthenticationError`). Bounds: the 8 s call must be sent between T+8.0 and T+9.5 s (T = the time the creation request was sent), the 12 s call between T+12.0 and T+13.5 s; a call outside its bound is a fault of the harness (the load), not counted, and rerun once. A third call at T+11 s is recorded without an expectation.
- **E5** The relay uses the caller's own token (supplementary cells, per seed, on all 7 controllers): a `read` key on `POST /v3/machines/{id}:label` answers `403 forbidden` on every controller (members included: the voter that decides judges the caller's scope, not the member's certificate), the `admin` key on `PUT /v3/secrets/{name}` answers 2xx on every controller (a member relays a valid token), and the admin key on every `GET` row of the route table answers 2xx on every controller (positive control that the fixtures exist and the refusals above are about the credential and not about the route).
- **E6** The supplementary cells, counted apart: the same 78 routes x K1 to K7 x 2 variants on the two standbys m4, m5 give `401 unauthenticated` (expected: 2 x 78 x 7 x 2 = 2,184 per seed); X1 to X4 x 78 routes x 2 variants on the 5 machines and the 2 standbys give `401 unauthenticated` (7 x 78 x 4 x 2 = 4,368 per seed); the socket-only routes (9 route and method pairs x K1 to K7) give `403 forbidden` on the 7 controllers; the peer relay endpoint (3 paths x K1 to K7 x 2 variants) gives `401` on the 7 controllers.
- **E7** Live cluster, the commands and the SDK as a client sees them: 10 read routes (`apps`, `machines`, `secrets`, `tokens`, `jobs`, `volumes`, `certificates`, `webhooks`, `cluster/status`, `machine-scale`: the SDK calls `apps.list`, `machines.list`, `secrets.list`, `tokens.list`, `jobs.list`, `volumes.list`, `certificates.list`, `webhooks.list`, `status`, `machine_scale.get`) through the SDK with a wrong-secret key and with a revoked key, on each of the 7 controllers: each call raises `AuthenticationError` (code `unauthenticated`), 140 of 140 (once, in seed 0); on 3 voters `nca --context <context with the revoked key> apps` exits non-zero with `unauthenticated` and prints no app id. The 10 routes with no credential at all are the K1 cells of E1.
- **E8 negative control.** The mutant `mut-SEC-028` (`member-relays-as-itself.patch`: a member relays to the voter without the caller's `Authorization` and marked as its own local operator, so the voter treats the relayed request as coming from the member's operator, which is admin) is built from commit `f9505e7c` and the same check runs on it for seeds 0 and 1. It must fail E1 on the members m6 and m7 (cells answered other than `401`, for the kinds that reach the relay, K3 to K7), fail E5 (the read key on a write through a member is not `403`), and the check must exit non-zero. On the mutant, a lane of a member stops at its first answer `2xx` to a write route, so the control does not destroy the fixtures; this is the only difference of the control from the product run and is in the code before the run.

An answer that is no decision (no answer at all, 502, 503, 504) is repeated up to 3 times after 1.5 s, as in SEC-202; the number of repeats is reported, and the cell is judged on the last answer. A repeat does not loosen any expectation: a final answer other than the expected one fails the cell.

## "Identical" and "unchanged", defined

API dump: as above, taken through m1 (a voter) with the admin key; lists sorted by id; `leader_id` is not compared (it moves under host load). Stored state: `nca cluster backup` of m1, m2, m3 read with sqlite3 on the host and deleted at once, a SHA-256 over the rows of each table (135 tables) except `applied`, `state_meta.webhook_term`, `usage_*` and the rows of `token` that have a `run` key. A quiet gate (two dumps and two stored reads 3 s apart equal) must pass before each seed's baseline; it is tried up to 20 times.

## Per seed (seed `s`, `random.Random(s)`)

1. Make the seed's tokens: R (read key, confirmed, then revoked), W (read key for K5 and X1, confirmed), V (a read key, the victim of the row `tokens.revoke`), E (read key with `expires_in` 45 s, confirmed, for K6), the pending token of the row `tokens.confirm`, and the timeline key T (SDK `tokens.create`, `expires_in="10s"`). Run the timeline calls (E4) in a thread and wait for it (T is gone from the token list at 10 s, before the baseline).
2. Quiet gate, baseline dump and stored state.
3. Positive controls part 1 (E5 reads of the admin key) are taken before the baseline, so that they cannot move it; the writes of E5 come after the refusals.
4. The blocks: for each of K1 to K7 and X1 to X4, in the order drawn from the seed (the K6 block sits at a slot between the 3rd and the 8th and waits until 1.0 s after E has expired): a dump, then all 7 controllers in parallel (one lane per machine, each lane sends its 78 x 2 requests in the order drawn from the seed, pauses drawn from the seed), then a dump. The lanes overlap; request and answer times are in the raw data.
5. The supplementary phases (the standbys and the extra kinds are inside the blocks above; the socket-only and peer cells are sent after the blocks, between two dumps), a stored-state read, the E5 positive writes, clean-up of what the seed made.

## Not covered by design

`usage.*`, costs, prices (1.2.3); `registries.*` and `secrets.rotate` do not exist on 1.2; the record's phrase "every machine, voter or member" is read for the controllers; a worker is not in the fleet (named above); the stored state of the members and standbys is not read (members hold none; the standbys' state is the voters'); the relay is not observed in a log (no line is written for it), it is shown by the control (a patched relay changes the answer) and by E5; the SDK is used for the token timeline and the live part only, every other call is a raw HTTPS call of my own (Python standard library) so that malformed credentials can be sent; no certificate is ever requested (the routes of fixtures use no domain).

## Time

About 4 minutes to bring the fleet up, 6 to enrol it, 3 for the fixtures, then about 100 s per seed: about 35 to 40 minutes for the 20 seeds, about 55 minutes with the setup. Below the edge of 60 minutes; nothing is cut. The control run, 2 seeds, takes about 12 minutes with its setup.
