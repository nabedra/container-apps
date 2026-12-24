# SEC-026: expectations, readings and bounds, fixed before the first run

Record: SEC-026 "No plaintext credentials at rest" (frozen text: `python3 ~/nca123/bin/show.py SEC-026`). Binary `nca-f9505e7c`
(sha256 starts `bc55bdb1`). The negative control is a mutant built from `f9505e7c` with `plain-key-unsealed.patch`.

## Readings (the README table, and what no table covers)

| The record says | Read on 1.2.2 as | Source |
|---|---|---|
| `registries.set` with a registry password | `PrivateImage(ref, credentials=Login(username, password=Secret("reg-pass")))`; the password is the value of the secret `reg-pass`, set with `secrets.set` (the password and the registry's own htpasswd entry are sentinel S3) | README table (`registries`), v3.md "Private images" |
| `secrets.rotate` | a second and a third `secrets.set` of the same name; "rotated twice" is three values V0, V1, S2 of one secret, S2 last | README table (SEC-022 row) |
| the secret a `Webhook` signs with | `Webhook(id, url, events, secret=Secret("hook-key"))`, the value of `hook-key` is S4 | v3.md |
| `secrets.remove` | `DELETE /v3/secrets/{name}` (still there) | v3.md |
| "simulated secrets-at-rest scan" and "live cluster of 3" | the live cluster of 3 controllers (m1, m2, m3) with the scan done on the machines' files (INPROCESS.md: there is no in-process harness on 1.2) | INPROCESS.md |
| "the state stores and their journal files", "the local store and its cached view" | the files under `/var/lib/nca` (`raft.db`, `state.db`, `local.db`, `snapshot.db`, SQLite `-wal` and `-shm` files, `tls/`) as they are; whatever files exist are searched, none is named in advance | the record |
| "the journal" | both readings: the SQLite journal files (in the file scan) and the systemd journal of each machine (`journalctl -o cat`, all units) | the record |
| "the daemon's logs" | the systemd journal of each machine (the daemon logs to the journal) | `nca.service` |
| "the revision specs of `apps.history()`" | `GET /v3/apps/{id}/history`, read through the SDK and as raw bytes | v3.md |
| "Actions run URL" | not covered: no Actions run is dispatched by a tester | RULES.md |
| a limitation: daemon-scope webhook secrets | a daemon-scope webhook (`nca local-webhook`) is not created; its root-only local store is not tested | the record |

Release 1.2.3 replaces usage rows, prices and costs; the record has no sentence about them, so nothing is left out for that reason.

No table covers: the reading of "registries.set" as a secret reference is derived from v3.md (a literal password is refused), and
"rotated twice" as three `set` calls is derived from the SEC-022 row. "A sentinel of 32 bytes" is read as 32 ASCII characters
(a secret value is a UTF-8 string): 32 random characters over an alphabet of 82 printable ASCII characters that no JSON writer escapes (letters, digits and `!#%*+,-.=?@^_~[]{}()`), redrawn until the standard and
the URL-safe base64 text of the value differ (so that the two forms are two different texts). Sentinels: S1 (secret `plain-key`),
S2 (final value of `rotated-key`), S3 (registry password), S4 (webhook signing secret); also searched: V0 and V1 (the earlier values of
`rotated-key`) and R (the value of the removed secret `gone`). That is 7 values, 4 forms each.

## Setup

3 controllers m1 (init), m2, m3 (join); m4 is a fresh machine for the restore. Compaction is made reachable with
`snapshot_logs_since_last = 30` in `/etc/nca/config.json` of the three controllers (default 10000), followed by 1100 further secret
writes (the log keeps 1000 entries behind a snapshot, `raft/mod.rs`), after the sentinels were written. A private registry
(`registry:2.8.3`, TLS, htpasswd with the password S3) holds the app image; no machine holds the image before the deploy. The webhook
receiver runs in the client container, verifies each delivery with `webhook.verify` and the secret S4, and logs only the verdict.
Three apps `sec026-a/b/c` (one per controller, by a machine label) declare the image as `PrivateImage` with `Login(password=Secret("reg-pass"))`
and the environment `PLAIN` = `Secret("plain-key")`, `ROTATED` = `Secret("rotated-key")`; the container prints sha256 of the two values
(never the values) so that "started with the secrets" is checked from the pod's log.

## Expectations (each is a line of `checks.json`)

1. The anonymous request to the registry gets 401. No machine holds the image before the deploy.
2. The cluster has 3 controllers, all active, with a leader.
3. `secrets.set` of `plain-key`, `reg-pass`, `hook-key`, `gone`, `rotated-key` answers 200 with version 1; two more sets of `rotated-key` make version 3.
4. The 3 apps deploy; each has exactly one ready pod; the three pods are on three machines; each machine pulled the image (it holds the image;
   the registry log shows authenticated 200 GETs of the manifest and blobs from the address of each machine); the hash printed by each pod is that
   of S1 and V0. After each rotation the apps roll and each has one ready pod whose own log shows S1 and V1, then S1 and S2.
5. The webhook is delivered: every delivery the receiver logged has a verified signature (made with S4); at least one delivery.
6. `secrets.remove("gone")`: `gone` is no longer listed. 1100 writes answer 200. Each controller's `raft.db` has a purged log id and a
   `snapshot.db` exists (this shows the compaction; if it does not happen, that sentence of the record's SPEC is reported as not observed).
7. `nca cluster backup` and `nca cluster restore-authority` succeed on m1.
8. Daemons stopped on the 3 controllers (`systemctl is-active` not `active`).
9. **Scan 1 (the PASS scan)**: every file under `/var/lib/nca`, `/etc/nca` and `/run/nca` of m1, m2, m3 (tar of the three paths; the container runtime's
   data directory `/var/lib/docker` is not searched), the output of `journalctl` of each machine, the backup file and the raw bodies of the API reads
   (apps, app history, status, pods, secrets metadata, webhooks, deliveries, events, machines, tokens, a dry-run preview of the 3 apps) are searched
   for each of the 7 values in raw, hex (lower and upper case), base64 (padded, unpadded, and the three alignments inside a longer stream) and base64url
   (the same): **0 hits** for each of the 28 pairs. The number of files, bytes and tar exit codes are reported; a path missing because systemd removes
   `/run/nca` with the stopped daemon is reported as such.
10. **Scan 0 (extra)**: the same file scan with the daemons still running (reaches `/run/nca`): 0 hits.
11. **Positive control**: a file under `/var/lib/nca` holding S1 raw (on m1), S3 hex (m2), S4 base64 (m3), S2 base64url (m1) is found: each planted file
    reports exactly its sentinel and form, and no other sentinel. The files are removed after the scan.
12. **Daemon restart**: the 3 daemons start; the cluster has a leader and 3 active machines and the 3 apps are ready and show S1 and S2; the daemons are
    stopped; **scan 2** (same sources, new API reads, same backup file): 0 hits.
13. **Restore**: `nca init --restore` on m4 with the backup succeeds (the old daemons stay stopped); the restored cluster lists the 4 secrets and the 3 apps;
    m4 is stopped; **scan 3** (m4's three directories, its journal, the backup file, the restored cluster's API reads): 0 hits.
    Observation, not a pass line: a label on m4 lets the restored `sec026-a` start there and pull with the restored registry password.
14. The files this run wrote (log, tables, checks) hold none of the 7 values in any form: 0 hits.
15. Limitation observation (not a pass line): the container runtime's own files on each controller (`/var/lib/docker/containers`) hold S1 and the
    rotated value in raw form, because the workload was started with them; the number of files is reported.

## Negative control (mutant `mut-SEC-026`, `plain-key-unsealed.patch`, built from `f9505e7c`)

The patch makes `PUT /v3/secrets/plain-key` store the value unsealed (`api/v2/secrets.rs`), and `DataKey::open` return a 32-byte stored value as it is
(`auth/mod.rs`) so that the cluster keeps working with the stored plaintext. Same script, same checks, on the mutant binary (a debug build, as the
mutant script builds). Prediction, written before the run: expectations 1 to 8, 11 and the working of the cluster hold as on the product; expectation 9
fails with hits of S1/raw (and no other sentinel) in the replicated state of the controllers (`raft.db` and `state.db`, `snapshot.db` if present) and in the
backup file; scan 0 fails the same way; scan 3 fails with S1/raw in m4's `state.db`. The harness exits 0 in control mode when the 0-hit check of scan 1 failed
with S1/raw as the only sentinel found.

## Bounds

No time bound. Load average is recorded at the start, after the cluster is up, before scan 1, after scan 2 and at the end. The binary of the product run is
`nca-f9505e7c` (release build); the mutant is a debug build of the same commit plus the patch.

## Addendum, written after the first complete product run and control run and before the second ones

The first product run (31 of 31 expectations met) and the first control run (S1 raw found, no other sentinel) are kept as `run1`. Reading the control
showed two gaps in the scan, both of the harness and not of the product:

1. The control found S1 in `state.db`, `snapshot.db` and the backup but not in `raft.db`. The cause: the compaction (1100 writes) had purged the log entries of the
   sentinel writes (purged index 259 to 261, the log then starts at index 257 to 262) before the scan. Nothing in run1 looked at the log while it still held them.
2. A replicated log entry is JSON, and a byte string in it is an array of decimal numbers, so a plaintext value would not show as text in `raft.db`.
   The raw, hex, base64 and base64url texts cannot match it.

Added for the second runs (the counted ones are run2): (a) a fifth form, `json-bytes` (the 32 byte values as decimal numbers separated by `,` or `, `), searched in every
unit next to the record's four; it is reported as an addition; (b) **scan pre**: the same file scan with the daemons running, after the sentinels were written, the apps
rolled, the webhook delivered and the secret removed, and before the 1100 writes, with the log index range of each controller's `raft.db`: 0 hits for 7 sentinels x 5 forms;
(c) the positive control also plants `json-bytes` of V0 (on m2). Everything else is unchanged. Prediction for the second control run, written before it: scan pre
and scan 1 fail with S1 in `state.db` (raw), `snapshot.db` (raw, where a snapshot exists), the backup (raw); scan pre also finds S1 in `raft.db` as `json-bytes`; no other sentinel is found.
The 0-hit lines of the product run are judged for 7 sentinels x 5 forms.
