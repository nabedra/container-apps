# VDEP-006 configuration updates and routine diagnostics

**Observed on the 1.2.0 candidate on 2026-12-13.** Every clause of the pass criteria was exercised on one build: SHA-256 `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` (`nca-1.2.0`, the Linux x86-64 release binary of the candidate). The scan found zero matches for every canary outside the exclusions, two equal sets gave one version, and every seeded canary was detected in a separate control fixture. The verdict is the orchestrator's. One limit applies to the journal clause and is stated below: at the default log level the daemons write no line for the exercised operations.

## Topology and build

The disposable WSL Docker fixture `nca-p006` (subnet `172.31.203.0/24`) ran three voting controllers m1, m2 and m4 and the worker m3. The helper checked the SHA-256 of `/usr/local/bin/nca` on m1 to m4 and on two further machines before it started: m5, which joins the cluster during the run, and m6, which hosts the separate control cluster. All six matched the candidate. The fixture was rebuilt from scratch before the run (a fresh cluster, admin key and journals), because a rehearsal of the helper had seeded control values into the earlier fixture.

## Canaries

Each run draws new random values and keeps them in memory only. Nothing in this note or the assets holds one.

- Secret value: two (`secret-v1`, and `secret-v2` for the changed set), each with a quote, a backslash, a tab, a newline, an accented character and a slash, so that the JSON-escaped, Rust-debug and base64 forms differ from the plaintext.
- Registry password: one, with a quote, backslash, accented character, slash, plus and equals.
- Webhook key: one, 64 hex characters, the signing secret of two webhooks.
- API keys: seven. The fixture admin key from `nca init`; five issued through the SDK (read, infrastructure, deploy, one revoked right after issue and one that expires after 3 s); and one issued through `nca token create`. The secret segment of each key is a second needle.
- Join token: one, from `machines.invite`. The bearer inside the `ncaj_` envelope is a second needle.
- Two more values that are not among the five kinds, reported apart: a provider failure message sent in a `:failed` callback, and a literal sent in a malformed deploy.

The random part of each secret and password is also a needle of its own, so a value split across journal lines or trimmed at its ends is still found.

## Scanner

[canary_scan.py](../../helpers/coordination/VDEP-006/canary_scan.py) looks for each needle in plaintext, JSON-escaped (ASCII escapes, raw UTF-8, escaped slashes, and Rust's Debug escapes, since the daemon logs with `tracing`), base64 (standard and URL-safe at all three byte alignments), hex in both cases and percent-encoding. A match is reported by source, canary kind, encoding and the surrounding 40 bytes on each side with every canary replaced by a placeholder. The scanner reads the raw bytes of each capture. Journals were read in four forms: `-o cat -a` (all fields shown), `-o json`, `-o export`, and all units in `-o cat -a`.

## What was driven

[candidate_run.py](../../helpers/coordination/VDEP-006/candidate_run.py) ran once on the candidate and kept 428 captures (10,831,932 bytes) in memory before scanning. All 14 phases completed. [Results](assets/VDEP-006/canary-scan-1170c46.jsonl)

| Operation | What was done | Observed |
|---|---|---|
| Registry login | `registries.set` with the password canary, then get, list and test (SDK and CLI) | stored and read back; the daemon's own test reports `registry HTTPS request failed` because the fixture registry speaks plain HTTP |
| Credential issuance | four SDK keys, one CLI key, one worker join token with its bootstrap script | all issued; the revoked key and the 3 s key later answered 401 |
| Successful deploy | preview and commit of an app with the secret as an environment variable and a projected file; webhook, secret and registry in place | app ready; the file and the variable inside the container matched the SHA-256 of the secret (authorized delivery, outside the scan) |
| Secret update | two equal sets through the SDK, one through the CLI, then a changed value | versions 1, 1 and 1 (SDK first, SDK second, metadata read); the CLI equal set left version 1; the changed value gave version 2, a new ready pod in generation 2 and a projected file matching the new value |
| Malformed deploy | six raw bodies (truncated JSON, wrong type, unknown field, invalid port with a secret reference, missing secret, unresolvable image), an invalid SDK declaration, a refused SDK deploy, and two CLI deploys | all six raw bodies answered 400; the CLI errors and SDK exceptions were scanned |
| Invalid authentication | no key, forged key, revoked key, expired key, join bearer and join token as API keys, read key on admin routes, deploy key outside its allowlist, infrastructure key on backup; CLI with a stored revoked key | 401 for no key, forged, revoked, expired and join bearer; 403 for the rest; the CLI exited 1 twice |
| App failure | an app that exits 3 at once, with the secret as variable and file | failure events observed; status, pods, history and logs read |
| Job failure | a job that exits 7 with `retries=1` and the secret | run failed with exit code 7 after 2 attempts |
| Provider callback | a persistent volume: create, detach and delete answered with the infrastructure key; a read key (403), an unknown request (404) and a wrong body (400) refused; a shared volume failed with provider text | create, detach and delete answered 200; the failed volume showed state `failed` |
| Event delivery | two signed webhooks to an HTTPS receiver on the fixture gateway; `webhooks.test` and the deliveries list | the receiver got 40 requests, 40 of 40 verified with the webhook key; 32 deliveries `delivered` at the time of the list |
| Join | `nca join` of m5 with the seeded token, then the same token again by HTTP and by CLI | m5 active; the reused token answered 410; the second CLI join exited 1 |
| Diagnostic exports | cluster status, resources and metrics, machines and their pods, metrics and drain, tokens, secrets, registries, webhooks, jobs, runs, apps, volumes, events, usage, restore authority (HTTP and file), `nca status`, `nca logs` and more than 20 other CLI reads | 200 on all but `events?scope=daemon` (403, socket only) and `prices` (404, none set) |
| Backup | `GET /v3/backup` and `nca cluster backup` on m1 | 921,664 bytes each, both SQLite files that hold the app IDs |

The webhook receiver is in the helper. It uses a one-day CA that the controllers trust for the run, and each controller was restarted twice, once to load the CA and once to drop it.

## Scan counts

Zero matches in every source. Counts are captures and bytes per group; every row has 0 matches for every canary kind in every encoding.

| Group | Captures | Bytes |
|---|---|---|
| API responses outside issuance (2xx) | 126 | 58,438 |
| API error responses (4xx) | 29 | 4,157 |
| Previews | 2 | 2,734 |
| History | 2 | 1,602 |
| Events (list and webhook deliveries list) | 28 | 28,144 |
| Watch events (raw NDJSON, 47 lines) | 1 | 13,630 |
| Controller journals (m1, m2, m4; four views each) | 12 | 1,353,468 |
| Worker journals (m3 and m5; four views each) | 8 | 354,783 |
| CLI stdout | 45 | 185,334 |
| CLI errors (stderr) | 46 | 1,291 |
| SDK exceptions | 3 | 311 |
| Diagnostic exports | 32 | 22,340 |
| Raw backup (API and CLI) | 2 | 1,843,328 |
| Webhook receiver (headers and bodies of 40 requests) | 80 | 23,005 |
| Workload logs | 3 | 92 |

Outside the criteria and also at zero: the database files of m1 and m3 (`state.db` and WAL, 6,928,720 bytes), and the two values that are not among the five kinds. The trace of the run was scanned for the canaries as well: 0 matches. Per-source counts are in the results file, one line each.

### Exclusions applied

- Issuance and bootstrap responses (7 captures): `POST /v3/tokens` five times, `nca token create` stdout once, `POST /v3/machines:invite` once. They carry the one-time API key, or the join token and its bootstrap script, to the requester, which the criteria name as authorized. The helper recorded which kinds each excluded capture holds: only `api_key` in the first two, only `join_token` in the invite. The confirm calls that follow are not excluded and were scanned.
- Secret delivered to its own workload: the file and the environment variable inside the container hold the secret by design. This is not NCA output and was not scanned. The helper compared SHA-256 digests to show that delivery happened, and nothing else about it is claimed.
- Signature material sent to the webhook receiver: not excluded in practice. The 80 receiver captures were scanned and have 0 matches. The signature is an HMAC, so the key is not in it.
- Workload-authored output: the workloads print fixed text and never a canary, so the logs were scanned in full and the exclusion was not needed.

## Journals

At the default log level the daemons write no line for the exercised operations. Over the run window the journals held 108 lines on m1, 78 on m2, 76 on m4, 0 on m3 and 12 on m5. They are daemon start and stop, Raft elections and heartbeats, SWIM, pod DNS and the join of m5. The controller restarts needed for the receiver CA account for most of them. No line names a request, a secret, a credential or an app. [Message shapes](assets/VDEP-006/journal-message-kinds-1170c46.txt) · [helper](../../helpers/coordination/VDEP-006/journal_kinds.py)

This explains the four zero-byte journal queries of the earlier run. The window of that helper held about 30 seconds and no restart, and the daemons wrote nothing in it. It was not a failed query: the same query returns content when the daemons log. The scan does not rely on the window. It reads the whole journal of each of the five machines since boot, 20 reads in all (four views of each machine), and one of the views holds every unit, so Docker and containerd are included. No machine's NCA journal had a suppressed-message marker. A debug or trace log level was not exercised.

## Equal sets

Two equal writes returned versions 1 and 1; the metadata read returned 1; the CLI equal write left version 1; the app kept its ready generation 1 pod. A changed value returned version 2 and produced a new ready pod in generation 2.

## Controls

Both controls use the same scanner on the same canaries.

- Offline fixture: each of 12 canaries (the seven API keys, the join token, two secrets, the registry password, the webhook key) in each encoding that has a pattern of its own (42 pairs), in each of five capture shapes (API body, journal text, CLI stderr, raw database, receiver request), 210 files in a temporary directory removed afterwards. 210 of 210 were detected as exactly their canary and encoding, and none as another canary. The 18 remaining pairs are the JSON-escaped and percent-encoded forms of credentials that contain no character those encodings change, which equal the plaintext; the API body shape covers them as JSON documents.
- Separate control cluster: `m6` was initialised as its own one-machine cluster after the scan, with its own admin key, journal, database and backups. Each of the 42 seeds went into four channels and was read back with the same readers: the machine journal (`journalctl -a -o cat`) 42 of 42, CLI stdout capture 42 of 42, a real backup file with the seeds appended 42 of 42, and an API app read that returns declared literal values 42 of 42 as its own canary and encoding (12 of 12 canaries). None was confused with another canary.
- A development check before the run put five sample canaries at 7 prefix lengths and 4 suffix lengths in standard and URL-safe base64 (280 cases) and found them all. It had caught a wrong alignment in the first version of the base64 patterns, which was fixed before the run.
- The earlier helper's positive controls, rerun on the candidate: 2 plaintext, 4 JSON-escaped and 2 base64 detections.

## Earlier helper on the candidate

The unchanged earlier helper ran once on the candidate through a wrapper that replaces only its fixture-name check. It reported 0 matches over 78 captures (42,497 bytes), equal sets with versions 1 and 1 and the same pod, a changed value with version 2 in generation 2, and the cleanup confirmation. Its journal reads returned 0, 0, 0 and 1,050 bytes for m1 to m4. [Results](assets/VDEP-006/diagnostics-candidate-1170c46.jsonl) · [wrapper](../../helpers/coordination/VDEP-006/diagnostics_candidate.py) · [helper](../../helpers/coordination/VDEP-006/diagnostics.py)

## Not exercised

- A registry that challenges for credentials. The fixture registry is plain HTTP, the daemon's own login test fails on it, and no pull proves that Docker presented the stored login. The password was stored, read back, listed, tested and scanned everywhere.
- Debug and trace log levels.
- An infrastructure job that receives a credential in its environment. The provider callback ran through an HTTPS webhook and an infrastructure API key instead.
- A real cloud provider.

## Commands

```bash
export LIVE_PREFIX=nca-p006 LIVE_SUBNET_PREFIX=172.31.203 PYTHONDONTWRITEBYTECODE=1
export NCA_BIN=$HOME/nca120p/bin/nca-1.2.0
helpers=docs/testing/1.2.0/daemon/helpers
bash $helpers/shared/live.sh prepare && bash $helpers/shared/live.sh enroll
bash $helpers/coordination/VDEP-006/extra_machine.sh m5 up   # joins during the run
bash $helpers/coordination/VDEP-006/extra_machine.sh m6 up   # control cluster
coord=$helpers/coordination
export PYTHONPATH=sdk/python/src:$coord:$coord/VDEP-006
sha=1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153
python3 $coord/VDEP-006/diagnostics_candidate.py $sha > diagnostics-candidate-1170c46.jsonl
python3 $coord/VDEP-006/candidate_run.py $sha m5 m6 > canary-scan-1170c46.jsonl
python3 $coord/VDEP-006/journal_kinds.py START nca-p006 m1 m2 m4 m3 m5 > journal-message-kinds-1170c46.txt
```

[Local fixture](../../helpers/shared/README.md) · [Earlier results on build 7c75af8](assets/VDEP-006/diagnostics-7c75af8.jsonl)
