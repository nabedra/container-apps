# SEC-032 expectations (written before the first run, not changed after it)

Record: "Token secrets are stored only as hashes, in every store and retry record" (first attempt). Product: daemon binary `nca-77423c0a`,
tree `77423c0a`. Cluster: 3 controllers (voters) on 3 Docker machines `m1` (runs `nca init`), `m2`, `m3` (join as controllers); the
record's "simulated cluster of 3 voters" is run on this live cluster (briefs/INPROCESS.md). Seed 32 (the record's number): it chooses
which controller issues, replays and uses each credential.

## Reading of the record (fixed before the run)

- `tokens.create(scope=...)` of 1.2.2 issues `admin`, `read`, `infrastructure` and `deploy` keys. The record's `tokens.create(scope="join-as-worker"
  | "join-as-controller")` is read as `machines.invite(role="worker" | "controller")` (README reading table SEC-004, PYCOR-032). "A
  `machines.invite` token" is read as one more worker invite, issued by an `infrastructure` key (the other path that may invite) with labels and
  `max_uses`. The `deploy` scope is added to the record's scopes ("every scope"); it needs `workloads=["app/sec032-web"]`.
- "The journal" is the daemon's journal (`journalctl -u nca`, `nca logs`); the whole journal of the machine is read (`journalctl -o cat`). "The
  replicated log" is `raft.db`; "the state stores" are `state.db`; "every machine's local store" is `local.db`, all under `/var/lib/nca`.
  "The retained idempotency records" are the rows of the table `idempotency` of `state.db`, and the idempotency part of the Raft entries.
- A credential has a complete value `V` and a secret part: for a key `nca_v1.<meta>.<secret>` the secret is the base64url text of 32 random
  bytes; for a join token `ncaj_<base64url(JSON)>` the bearer `nca_tok_<id>_<secret>` inside the JSON. The three forms scanned for each
  credential: `V`, the secret text, the secret as raw bytes (and for a join token the bearer text). Each in these encodings: raw, hexadecimal
  (lower and upper case), standard base64 and base64url (padded or not: the characters fully determined by the bytes, at each of the 3
  alignments the bytes can have inside a longer text), and the decimal list `12,34,...` (the form `Vec<u8>` takes in the JSON of the Raft log).
  Beyond the record's three encodings: hexadecimal and the decimal list.
- The scan reads (a) every regular file under `/var/lib/nca` of each machine as raw bytes, from a tar stream, nothing written to disk, (b) every
  cell of every table of every SQLite file there, from a copy in `/dev/shm` (a value split over overflow pages is whole there), (c) the journal,
  (d) `/etc/nca`, `/run/nca` and `/root` of each machine, (e) 3 backups from the sockets (`nca cluster backup`) and 1 from `GET /v3/backup`.
- 1,000 created credentials = 800 keys (200 each of `admin`, `read`, `infrastructure`, `deploy`) and 200 invites (100 worker, 100 controller),
  all issued by the first admin key, in 10 batches of 100. Credentials in the scan: those 1,000, the 7 of the kind matrix, the key printed by
  `nca init`, and the 2 join tokens (`nca machine invite`) the joining controllers used: 1,010.
- Not in the table: the record writes `tokens.create(scope="join-as-*")`; the 1.2.2 refusal of that call is observed (E7) and the reading above is used.
  "Actions run URL" of the evidence line: no Actions run was dispatched (rules of this run).

## Expectations

Kind matrix: 7 kinds (admin, read, infrastructure, deploy keys; worker invite, controller invite, the infrastructure-issued worker invite), one
credential each, `POST` with a fresh `Idempotency-Key` (32 hex chars).

- E1: each issuing `POST` answers `201` with `value` and an `id`; the scope equals the one asked for (7 of 7).
- E2: before the confirm, the same `POST` (same key, same body, same bearer) sent to each of the 3 controllers (21 replays) answers `201` with a
  body byte-identical to the original (the value included) and the same `id`.
- E3: before the confirm, and again after the replays, the token is inactive: its id is not in `GET /v3/tokens` (all pages) on any of the 3
  controllers (3 x 7 x 2 listings), and the value as bearer is refused `401` on each controller.
- E4: `POST /v3/tokens/{id}:confirm` answers `200` with `active: true`; afterwards the id is in the list of every controller exactly once, a key
  answers its own route `200` (admin `/v3/tokens`, read `/v3/apps`, infrastructure `/v3/machines`, deploy `/v3/apps/sec032-web`), a join token
  answers `403` on `/v3/tokens` (a join principal; it was `401` before).
- E5: a retry after the confirm (same key) still answers `201` with the identical body and the id is still listed exactly once.
- E6: the same `Idempotency-Key` and body from another admin key is not answered `201` (403 or 409) and the answer carries neither the
  value nor the id; with no credential `401`.
- E7: `POST /v3/tokens` with `scope` `join-as-worker` and with `join-as-controller` is refused `400 invalid`.

Bulk (1,000 credentials, 10 batches):

- B1: 1,000 of 1,000 issuing `POST`s answer `201`; the 1,000 `value`s are pairwise distinct, so are the 1,000 secrets and the 1,000 ids.
- B2: every secret decodes to at least 16 bytes (128 bits); I expect 32 (the source: `SECRET_LEN` 32, `ring::rand::SystemRandom`).
- B3: sanity of randomness, with bounds fixed here: over the 32,000 secret bytes the fraction of 1 bits is within 0.495 to 0.505; the chi-square
  of the byte values (255 degrees of freedom) is within 180 and 340; each of the 32 byte positions takes at least 230 distinct values in 1,000
  secrets; the longest common prefix of any two secrets is at most 4 bytes. This is not a proof of randomness; it only catches a counter or a
  pattern.
- B4: each credential's replay (same key, on a controller other than the issuer's) is `201` and byte-identical to the original: 1,000 of 1,000.
- B5: before the confirm, in each batch, each of the 100 values is refused `401` (before and after the replay), and none of the 100 ids is in the
  list of one controller (the controller of the batch, rotating): 1,000 of 1,000 and 0 of 1,000 listed.
- B6: each confirm answers `200`; afterwards all 100 ids of the batch are listed and each key answers its own route `200` (join tokens: `403`).
  If a follower answers `401` for a credential that was just confirmed, the same call is repeated once after 1 s, and both counts are reported
  (a retried one is not a failure of the record's sentences, it is a note on the follower's read).
- B7: the 1,000 credentials are listed by `GET /v3/tokens` with `value` and `bootstrap` null.

Stored state, after the daemons are stopped (`systemctl stop nca` on all 3, `systemctl is-active` is `inactive`):

- S0 (the scanner, before it reads any real file): a buffer holding, at random places, every form of 5 made-up credentials of the two shapes (the
  forms listed above) is searched, and every one of the forms is found (the number of needles found equals the number planted).
- S1: files under `/var/lib/nca` are read on 3 of 3 machines (names, sizes and SHA-256 of each file in `scan.tsv`).
- S2: 0 hits of any form of any of the 1,010 credentials in any file under `/var/lib/nca`, `/etc/nca`, `/run/nca`, `/root` of each machine (raw
  scan), and 0 in any cell of any table of `state.db`, `raft.db` and `local.db` (cell scan).
- S3: 0 hits in the journal of each of the 3 machines.
- S4: 0 hits in the rows of the table `idempotency` of each `state.db` (the table has at least 1,007 rows on each machine: one per issuing
  `POST` of the matrix and the bulk; the retained `response` of every `PutToken` row holds the fields `type`, `id`, `role`, `expires_at`,
  `uses_left` and no `value` or `bootstrap`), and 0 in the idempotency part of the log entries of `raft.db`.
- S5: 0 hits in each of the 4 backups.
- S6 (positive control): in the table `token` of each of the 3 `state.db`, for each of the 805 API keys (800 bulk, the 4 of the matrix, the key of
  `nca init`) `SHA-256(secret bytes)` equals the `hash` column of its row (32 bytes), and for each of the 205 join tokens (200 bulk, 3 of the
  matrix, the 2 used by the joining controllers) `SHA-256(bearer text)` equals the column (source: `auth/keys.rs` `issue_join_bearer`,
  `hash_token`): 1,010 of 1,010 on each machine, if the row still exists (a used or expired join token may be deleted: the count of those is
  reported and the 2 used by the joining controllers are the only ones allowed to be missing). The 32-byte value is also found in the raw
  bytes of `state.db` (and its `-wal`) and, as a decimal list, in `raft.db`. No `hash` column equals a secret. Reported without an expectation:
  for join tokens, how many rows equal `SHA-256` of the bare secret (the record says "hash of its random secret"; the source hashes the
  whole bearer).
- S7: each backup also holds the hashes found in S6, and its `token` table has `sealed_response` empty in every row (the documentation of
  `GET /v3/backup` says the issuance answers are left out).
- S8 (the 24-hour window): not observed as a bound (no clock change is allowed); only that a replay inside it works (E2, B4).

Negative control (mutant `mut-SEC-032`, patch `mutant.patch`, two files: the complete issuance answer is stored unsealed and is also copied into the
retained `idempotency` row under the request's key, and the replay reads it back unsealed): the same check on a cluster of that build must fail S2
and S4 (and S0 passes as before): hits of the form `V raw` for every one of the credentials in the `idempotency` table and in `token.sealed_response`
of each machine, and in the Raft log (hex form). E1 to E6 and B1 to B7 hold as on the product (the replay still works).
