# COR-201 expectations (written before the first run)

Record: an issued key is complete and shown once. Binary `nca-9aa443fe` (sha256 starts `b39d8312`), commit `9aa443fe`.
Cluster of the run: 3 Docker machines `m1`, `m2`, `m3`, all controllers (`nca init` on `m1`, `m2` and `m3` join as controllers), prefix
`nca-bl-cor201`, subnet `172.31.251`. The live run replaces the record's "in-process 3-controller cluster" (`briefs/INPROCESS.md`). One seed, `201`,
drives which controller issues and which uses each key, and which character of a secret variant C alters.

## Reading of the record (names only)

`tokens.create(scope=)` issues `admin`, `read`, `infrastructure` and `deploy` keys in 1.2.2 (`docs/api/v3.md`, "Routes and authorization"); the three scopes
of the record are judged on 10 keys each, and the extra `deploy` scope on 10 more keys, and these are listed apart. Everything else is read as written
(`/v2` is `/v3`). `deploy` keys require `workloads`; the app `cor201-web` (scale 0) is deployed first for them. The README reading table has no row for
this record and none is needed. Not covered by the table: "in-process" (decided: live). "Hash of the token metadata" is read as: the stored row has the
token's scope and state beside the hash.

## What is measured and how a sentence counts

Keys exist only in memory of the check process. Nothing prints or stores a key, a secret part, a hash of one or a sealed value; the log has field names,
lengths, counts and yes or no. `nca init` is run without `--json` (the form a person sees); its stdout and stderr are held in memory only.

### E1 `nca init` (sentence 1)

- E1a: stdout and stderr of `nca init` contain exactly 1 occurrence of a text of the form `nca_v1.<b64url>.<b64url>`.
- E1b: it has three parts split at `.`, the first is `nca_v1`, the second and third are unpadded base64url (alphabet `A-Za-z0-9_-`, no `=`).
- E1c: the metadata decodes to a JSON object whose field names are exactly `version`, `cluster_id`, `token_id`, `ca_certificate` (4 fields, no other),
  `version == 1` (an integer), `cluster_id` equals `cluster_id` of `GET /v3/info`, `token_id` is 12 lowercase hex characters, `ca_certificate` is one PEM
  certificate (`-----BEGIN CERTIFICATE-----`) with no `PRIVATE`.
- E1d: the secret part decodes to at least 16 bytes (observed value reported; the daemon issues 32).
- E1e: the first key authenticates on all 3 controllers (a read of `GET /v3/tokens`: status 200 on each).

### E2 40 keys (sentence 2)

- E2a: 40 keys are issued by `cluster.tokens.create`: 10 `admin`, 10 `read`, 10 `infrastructure`, 10 `deploy` (extra), spread over the 3 controllers by seed.
  Each `Token` returned has `value` set and the requested `scope`.
- E2b: each key passes E1b to E1d (same four fields, version 1, the cluster id, a token id equal to the `Token.id` returned, the same CA PEM for all 41 keys).
- E2c: the 30 secrets of the record's three scopes are pairwise distinct, so are the 40, and so are the 41 with the key of `nca init`; each is at least
  16 bytes (128 bits). Also reported: the longest shared prefix between any two secrets in bytes (expected 2 or less for random bytes; judged: no two
  secrets share their first 8 bytes), and the 40 token ids are distinct.
- E2d: each key, used as `api_key` of a new `Cluster` on a controller other than its issuer, makes one call that its scope allows and it succeeds
  (admin `tokens.list()`, read `apps.list()`, infrastructure `machines.list()`, deploy `apps.get("cor201-web")`) and, for `read`, `infrastructure` and `deploy`,
  two calls that its scope refuses, each raising exactly `ForbiddenError` (`tokens.list()` and `tokens.create(scope="admin")`). `admin` has no scope-refused
  call: its refusal half cannot be observed and is reported as not applicable.

### E3 listings (sentence 3), before and after the leader is killed

Listing = the SDK `tokens.list()` and `nca --json token list` (and the text form `nca token list`) on every controller that is up.
- E3a: every one of the 41 token ids (1 from init, 40 issued) appears in each listing, with `scope` as issued; `expires_at` and `uses_left` are shown (a field
  or an attribute, null where none); `value` is `None` (or absent) and `bootstrap` is `None` (or absent) in the SDK objects and in the raw JSON.
- E3b: no listing, raw text of the SDK's own responses included, has a field whose name contains `hash` or `secret`, and no listing text (SDK request answers,
  CLI JSON, CLI text) contains, for any of the 41 keys, the whole key, its secret part, the secret as hex or standard base64, or the SHA-256 of the secret as
  hex, base64 or base64url: 0 occurrences in total.
- E3c: also no answer of `GET /v3/cluster/status`, `GET /v3/info`, `GET /v3/events` (every page) and `nca cluster status` contains any of those forms: 0.
- E3d: after `systemctl kill -s KILL nca` on the leader's machine, a new leader is elected among the other two (time measured, load noted) and E3a to E3b hold
  on both survivors; after the killed daemon is started again they hold on all 3 controllers.
- Beside the record, one observation: one request with an `Idempotency-Key` repeated, as the documentation says an idempotent retry replays the sealed
  answer for 24 hours (`docs/api/v3.md`, backup paragraph). Reported as observed; it is not one of the 41 keys, and E3a counts 42 ids then (the 42nd is
  listed apart).

### E4 state store (sentence 4)

For each of the 3 controllers, the files `state.db*` of `/var/lib/nca` are read (the stored view: the SQLite file and its write-ahead log; the journal and
the backups are SEC-032's). A copy is opened with SQLite in a directory that is removed at the end.
- E4a: the table `token` has a row for each of the 41 ids, the row's `hash` equals SHA-256 of the key's secret bytes (41 of 41, on each of 3 controllers),
  the row's scope equals the issued scope, state `active`; the hash column never equals the secret bytes.
- E4b: a byte search of the files finds, for each of the 41 keys, the SHA-256 (raw 32 bytes, or its hex) at least once, and finds the secret in raw (32 bytes), in
  base64url, in standard base64 and in hex, and the whole key text, 0 times (41 of 41 keys, 3 of 3 controllers).
- E4c: the same on all 3 controllers again after the killed leader is back (reported).

### E5 negative control (altered key)

Raw HTTPS request (own TLS context, trusting the CA of the key) with `Authorization: Bearer <key>` to the route of the key's own allowed call. The same request
with the genuine key answers 200 (the pair is made just before).
- Variant A (judged, the record's control): the last character of the secret is replaced by the character whose 6-bit value is the original's XOR 32, which changes a
  data bit, so the decoded bytes differ (checked in memory for each key). Expected: status 401, error code `unauthenticated`, for 30 of 30 keys (and 10 of 10
  `deploy` keys, listed apart); the response does not contain the key.
- Variant B (the case the brief names): the last character is replaced by the one whose 6-bit value is the original's XOR 1. A 32-byte secret is 43 characters, and the
  last one carries 4 data bits and 2 padding bits, so this change leaves the data bits alone: a lenient decoder (Python's) gives the same bytes (checked in memory
  for each key). The daemon decodes with the Rust `base64` crate; my prediction is that it refuses non-zero padding bits (`InvalidLastSymbol`, because the
  decoder is configured for padding only), so 30 of 30 are refused with 401. Whatever is observed is reported as it is.
- Variant C (any character): one character of the secret chosen by seed 201 at a random position (the last character excluded), replaced by another that changes the
  decoded bytes (checked). Expected 401 for 30 of 30.
- Variant A is also sent through the SDK (`Cluster(endpoint, api_key=altered)` then the key's own allowed call): expected `AuthenticationError`, for 30 of 30.
- Each altered key goes to one controller chosen by seed; after the failover part the genuine keys still answer 200 (reported).

### Control run (mutant `mut-COR-201`)

`helpers/COR-201/mutant.patch` makes two changes in `daemon/src/auth/keys.rs`: `hash_secret` returns the secret itself (the store then holds the secret), and the
hash comparison in `verify_key` is skipped. The same check, run unchanged on a cluster of that build, is expected to fail E4a/E4b (the stored value equals the
secret, SHA-256 not found, the secret found) and E5 variants A and C (30 of 30 accepted, status 200) while E1 to E3 still hold. Variant B is not predicted
(the daemon's decoder is unchanged).

## Bounds

No timing bound is part of the record. Times (election, restart) are reported with `uptime`. A rerun is for a fault of the harness only, once.
