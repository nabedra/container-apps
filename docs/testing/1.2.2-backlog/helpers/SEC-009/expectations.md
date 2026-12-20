# SEC-009 expectations (written before the first run)

Record: "Idempotency keys never cross tokens". PASS line: simulated cluster of 3 voters and 2 members, 20 seeds; admin token A
sends `tokens.create(scope="read")`, `apps.deploy(app)` and `secrets.set(name, value)`, each with its own key; admin token B
resends each byte-identical with the same key, through the leader, a follower and a member. Every answer is `conflict`, no
body contains an id or field of A's responses, resource counts are unchanged. Control: A's own replays return the stored
responses. Negative control: a key lookup that ignores the token must return A's response to B.

## Reading (fixed before the run)

1. "Simulated cluster ... 20 seeds": run on a live cluster (the decision for records that name an in-process or simulated
   cluster). The cluster has 7 controllers (`fleet.sh up` with `FLEET_SIZE=7`, all enrolled as controllers). The daemon makes of
   them 3 voters, 2 standbys (`MAX_LEARNERS` in `daemon/src/cluster/mod.rs`) and 2 machines whose `nca status` role is
   `member` (controllers outside the serving group that relay a whole admin request to a voter, `daemon/src/api/relay.rs`).
   "2 members" are those 2 `member` machines; the 2 standbys are extra (1.2.2 adds them whenever there are more than 3
   controllers) and are tested as a fourth endpoint, counted apart. The reading tables do not say what a "member" is; this is
   the daemon's own word (`daemon/src/api/v2/local.rs`, `role`).
2. `tokens.create(scope="read")` is two requests in 1.2.2: `POST /v3/tokens` (its own key) then `POST /v3/tokens/{id}:confirm`
   (its own key). The record's write is the first; the confirm is judged as an extra with the same rules.
   `apps.deploy(app)` is `cluster.deploy(App(...))`, one `POST /v3/deploy` (an app with `scale=0`, image from the fixture
   registry). `secrets.set(name, value)` is `PUT /v3/secrets/{name}`.
3. "Admin token A / B": two API keys of scope `admin`, made once at the start by the root admin key with
   `tokens.create(scope="admin")`. A's requests are sent by the SDK of this clone (`sdk/python/src`) so that the key is the SDK's
   own; the harness records, below the SDK (hooks on `_Conn.send_all` and `Transport._call`, in the harness process only), the
   method, target, `Idempotency-Key` and body bytes of each write and the daemon's answer. B's resends are raw HTTPS requests
   with the same method, target, body bytes and `Idempotency-Key`, and B's bearer. A's replays (control) the same with A's bearer.
4. "Leader, a follower, a member": per seed and per write kind B resends through 4 machines: the Raft leader (read from
   `nca status` of every machine at the start of each kind), one voter that is not the leader, one of the 2 `member` machines,
   and one of the 2 standbys (extra). Which follower, member and standby, the order of the four resends, the machine that A
   first sent to, the order of the three write kinds and the pauses (0 to 0.3 s) between requests come from
   `random.Random("SEC-009/<seed>")`, seeds 1..20. The seed is in every line of the raw log.
5. "Every answer is conflict": HTTP 409 with `error.code == "conflict"` (shape taken from a baseline conflict: A's own key
   with a different body, which the daemon answers by the same rule).
6. "No body contains an id or field of A's responses": for the response of A (parsed JSON): F = every object key at any depth,
   V = every scalar leaf (strings, numbers, booleans). B's answer body (raw text, and parsed) must not contain (a) any key of F
   that is not a key of the baseline conflict body (the envelope: `error`, `code`, `message`, `request_id` as the daemon sends
   them), (b) any string leaf of V of 8 or more characters as a substring of the raw text, (c) any string leaf of V of fewer
   characters as equal to a string leaf of B's body that the baseline does not have at the same path, (d) any integer leaf of
   V of 1,000,000 or more as digits in the raw text. (Substring search of short leaves is not used: "read" is inside "already".)
7. "Resource counts are unchanged": around B's block of each seed (after A's three writes have reached all 5 machines that hold
   state, before the first B request, and after the last B request, again after convergence) the following are equal:
   from the leader's API with the root key `GET /v3/apps`, `/v3/secrets`, `/v3/tokens` (ids and versions) and
   `status().revision`; from the stored state of each of the 5 voters and standbys (`sqlite3 -readonly state.db`, `.dump` of
   `idempotency`, `token`, `secret`, `secret_meta`, `secret_version`, `resource`, `decl`, `app_decl`, `revision`,
   `revision_v2`, `deployment`, `certificate`, hashed in the harness, never printed) the content hash of every table. The
   `applied` index and the `event` table are not compared (every proposed command, also a refused one, advances the index;
   events are written by background work). The index delta is reported.
8. "A's own replays return the stored responses": after B's block, A resends each of the 3 write kinds (and the confirm) through
   the same 4 machines with the same bytes and key: HTTP status equal to the original and parsed JSON body equal to the
   original. Whether the bytes are equal is reported, not judged.
9. Not judged, reported: SDK key format and uniqueness (32 hex, all keys of A's writes distinct), the load average at start and
   end of each seed.

## Expectations (judged)

- X0 the cluster has 7 machines, 3 `voter`, 2 `standby`, 2 `member`, and each seed starts with a leader that is a voter.
- X1 A's writes succeed: 20 x 4 requests answered 2xx (token create 201 with a `value`, confirm, deploy, secret set); the SDK
  sent exactly one `Idempotency-Key` header on each; the 80 keys are distinct.
- X2 (record) B's byte-identical resends of the 3 write kinds through leader, follower, member: 20 x 3 x 3 = 180 answers, all
  409 `conflict`.
- X2b (extra) the same through a standby: 60 of 60. B's resend of A's confirm (key and body of A) through the 4 machines:
  80 of 80. B's resend with the same key and a different body (one machine per kind, chosen by the seed): 60 of 60.
- X3 no body of those answers contains an id or field of A's response (rule 6): 0 leaks in all the answers of X2 and X2b.
- X4 B's block changes nothing (rule 7): 20 of 20 seeds, API and stored state.
- X5 (control) A's replays of rule 8 of the 3 writes through leader, follower and member: 20 x 3 x 3 = 180 answers equal to
  the original (status and parsed JSON); extra: through a standby (60) and of the confirm through the 4 machines (80).
  (The first text of this line said "20 x 4 x 3 = 240"; the trial run showed that the harness sends 4 writes through 4
  machines, 16 per seed, and counted 12. The record's own 180 are unchanged.)
- X3c (detector control) the leak test of rule 6 finds fields and values when A's own response is given to it as the answer:
  4 of 4 writes in every seed.
- X6 after the 20 seeds every row of `idempotency` whose key was sent by A is bound to A's token id (80 of 80), no row holds
  B's token id, on each of the 5 machines that hold state.
- X7 (daemon source, read) the code that decides: `daemon/src/state/apply.rs` (stored key with another token or hash is
  `conflict` before dispatch), `daemon/src/api/v2/deploy.rs` `receipt` (the same for deploy and runs, before the image
  lookup), `daemon/src/api/v2/tokens.rs` `replay` (an owner check on the sealed answer).

## Negative control

`mutant.patch` (built with `~/nca123/bin/mutant mutant.patch ~/nca123/rel/mut-SEC-009 2d68f36e`): the key lookup ignores the
token in the three places that compare it: `apply.rs` (`token != k.token.0 ||` removed), `deploy.rs` `receipt`
(`saved.token != actor ||` removed) and `tokens.rs` `replay` (the owner check, the second guard of the credential's
disclosure, `if false && ...`). The same `check.py` runs against it unchanged. Expected: X2 fails for every B resend that
carries a stored answer (B's answers are 2xx and equal to A's original: for deploy, secret set and token create; the sealed
token answer with A's `value` goes to B), X3 fails for the same answers, X4 holds (a replay commits nothing), X5 holds, X6 holds.
The note says that with only the first two sites the token create would still be refused by `replay`'s owner check
(403 `forbidden`), read from the source and not run.
