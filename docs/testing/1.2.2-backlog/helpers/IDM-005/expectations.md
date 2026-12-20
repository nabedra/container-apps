# IDM-005: expectations, written before the first run

Record (frozen): "Simulated cluster, 3 voters, 30 seeds: deploy app A with key K, then deploy app B, `apps.stop` and `apps.remove` with K: each is `conflict`; the cluster revision, app revisions and event count stay as after A; an exact retry of A returns A's stored response. Deploys of A and B sent together with K through 2 machines: one commits. Negative control: a daemon whose key check ignores the request hash fails."

## Reading (names only; no number changes)

| The record says | Read as | Source |
|---|---|---|
| simulated cluster, 3 voters, fake runtime | the live Docker cluster `m1`, `m2`, `m4` (controllers, voters) and worker `m3`, real Docker on every machine | `INPROCESS.md` of this run |
| deploy app A / B with K | `POST /v3/deploy` with one `app` resource, raw HTTPS with `Idempotency-Key: K` (the SDK makes its own keys, so raw calls carry the chosen key) | [v3](../../../../api/v3.md) |
| `apps.stop`, `apps.remove` with K | `POST /v3/apps/{id}:stop` with body `{}` and `DELETE /v3/apps/{id}` with the same key | v3, "Routes and authorization" |
| cluster revision | `revision` of `GET /v3/cluster/status`, read through all three controllers | v3 |
| app revisions | `GET /v3/apps/{id}/status` (`revision`, `generation`, `stopped`, `state`, `started_at`, pod counts), `GET /v3/apps/{id}` `version`, `GET /v3/apps/{id}/history` ids | v3 |
| event count | the ids of every event of `GET /v3/events?cursor=0`, paged | v3 |
| allocation | pod ids, generation, machine and addresses of `GET /v3/apps/{id}/pods` and every container (id, name, start time, restart count, status) of the four machines' Docker. No table of the README maps "allocation"; it is read this way | none |
| message saying the key was used for a different request | `error.code == "conflict"`, status 409, message contains `different request` (the product text is `Idempotency-Key was already used for a different request`) | v2 6.1 |
| stored response | the status and the exact body bytes of A's first answer; also the `idempotency` row of K in `state.db` of each controller (`sqlite3 -readonly`) | v2 6.1, `daemon/src/state/apply.rs` |
| 30 seeds | `random.Random(seed)` for seeds 1 to 30 in each part; the seed picks the controller of each request, the order of the three refused requests, the key suffix and the jitter of the racing calls | |
| through 2 machines | two different controllers; the 6 ordered pairs of `m1`, `m2`, `m4` each get 5 seeds; the leader is read at the start of each seed | |

Not covered by the record's PASS text and not tested: "duplicated proposal" (nothing here can make the leader propose an entry twice). "Leader change between the two requests" is in the specification but not in the PASS line; part 3 does it 3 times as an addition, named so in the note.

## Parts

Every seed runs alone (the cluster revision and the event list are global, so seeds cannot overlap). A has `scale=1`, so it has a pod, an address and a container; B has another id, `scale=2`, another command, so a committed B would show as an app, 2 pods and 2 containers.

Part 1 (30 seeds): `POST /v3/deploy` A with K through controller c0 gives 200; wait until the deployment is `ready` and until two reads of the event list 2 s apart are equal; snapshot `S_A`. Then, in a seed-chosen order and through seed-chosen controllers, with the same K and token: deploy B, `:stop` A, `DELETE` A. Snapshot again after each. Then an exact retry of A (same bytes) through a controller other than c0, and a snapshot.

- E1.1: A with K is 200 `action: created` (30 of 30).
- E1.2: each of the 90 refused requests answers 409, code `conflict`, message contains `different request` (90 of 90).
- E1.3: after each refusal the snapshot equals `S_A`: cluster revision on each of the three controllers, app status (revision, generation, stopped false, state `ready`, started_at, pod counts), `version`, history ids, pods, the full list of event ids (so count and content), the list of apps (A only, B absent: `GET /v3/apps/B` is 404), every container of the four machines (so B has none), and per controller `state.db`: the number of `idempotency` rows and the row of K (request hash, response hash) (90 of 90).
- E1.4: the exact retry of A answers 200 with the same body bytes as A's first answer (30 of 30). E1.5: the snapshot after it equals `S_A` (30 of 30).
- P1.0 (precondition, not a sentence of the record): after A is ready the snapshot shows 1 ready pod, A not stopped, B absent, and the receipt of K on the three controllers with the hash of A's request. E1.6: A is removed at the end with a fresh key (200); its container is waited for before the next seed.

Part 2 (30 seeds): the same K2 for two deploys, A2 (scale 1) and B2 (another id, scale 2), sent from two threads that have finished the TLS handshake and wait on a barrier, through two different controllers, each after a seed-chosen jitter of 0 to 15 ms. Before: quiet, snapshot `S0`.

- E2.1: the two requests overlap: both were sent before either answer was complete (30 of 30). The send and receive offsets of each side are in the raw data.
- E2.2: exactly one answer is 200 and the other is 409 `conflict` with `different request` (30 of 30).
- E2.3: after the winner's deployment is ready and the events are stable: the cluster revision is `S0` plus 1 on all three controllers; the apps list gains exactly the winner; the loser is 404, has no pod and no container; the new events are not empty and none names the loser; the `idempotency` table of each controller has one more row, the row of K2 is the same on the three controllers and its request hash is the winner's.
- E2.4: an exact retry of the winner's request through a seed-chosen controller answers 200 with the same body bytes as the winner's first answer; a retry of the loser's request answers 409; the snapshot after both equals the one before (30 of 30). E2.5: the snapshot after both retries equals the one before them (30 of 30).

Part 3, an addition (3 rounds, seeds 1 to 3): A with K through a follower; settle; stop the leader's daemon (`systemctl stop nca` in its machine container); wait until a new leader is elected; send B with K through the other live controller: expect 409 and nothing changed on the two live controllers; retry A through the new leader: expect the stored 200 bytes; start the old leader's daemon, wait for 3 voters, expect the three controllers equal. The leader must be a different machine after the stop; if it is not, that is reported as it is.

## Negative control

A daemon built from `daemon/src/state/apply.rs` at `2d68f36e` with the request-hash comparison of the stored key removed (`token != k.token.0 || hash != k.request_hash` becomes `token != k.token.0`). The same check (parts 1 and 2, 30 seeds each) is run against a fresh cluster of that daemon. Expected: E1.2 fails for all 90 refusals (each is answered with the stored response of A, status 200, instead of `conflict`) and E2.2 fails for the second request of each of the 30 seeds (also answered 200 with the winner's stored response). Whatever else changes is reported as it is. E1.3 is expected to still hold in the control because a replay commits nothing; that is why it cannot be what tells the daemons apart.

## Not tested

Anything about `usage.query`, `usage.costs`, prices or price sheets (none in this record). Different tokens with one key (the record says "of the same token"). A third request kind sharing a key with a request of another token. Duplicated proposals.

## Addendum to the negative control (written while control 1 was running, before control 2 ran)

The first 24 refusals of control 1 showed that `deploy_b` with K is still answered `409 conflict` by the mutant of `apply.rs`, while `:stop` and `DELETE` with K are answered 200. The cause is a second check of the same rule in the deploy front door, `receipt()` in `daemon/src/api/v2/deploy.rs` (line 109 at `2d68f36e`), which compares the stored request hash before the entry is proposed. A daemon "whose key check ignores the request hash" has both checks without the hash, so control 1 does not fully build the daemon the record names. It is kept and reported as it ran. Control 2 is a second mutant, `ignore-request-hash-both.patch`, that removes the hash comparison in `apply.rs` and in `receipt()`. Expected on control 2, set now: E1.2 fails for all 90 refusals (each answered 200 with A's stored response), E1.3 and E1.5 hold, E2.2 fails for the second request of each of the 30 seeds (answered 200), E2.3 holds (one commit). Control 2 runs parts 1 and 2 with 30 seeds each, as control 1.
