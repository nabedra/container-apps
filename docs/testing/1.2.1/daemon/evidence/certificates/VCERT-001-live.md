# VCERT-001, live part: Python, `nca cert --json` and HTTP agree

Scope: the last two sentences of the pass criteria (live comparison of add, list, get, remove and of three error kinds). The accepted-forms and checks-table halves are covered by the in-process tests and are not observed here.

## What was run

```
LIVE_PREFIX=nca-vcertb LIVE_SUBNET_PREFIX=172.31.241 \
  python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca <output dir>
```

One run on three Docker machines (m1 controller and ingress, m2 worker with `--ingress`, m3 worker without), binary `nca 1.2.1 (admin API v3)` (`nca version`). The binary was built by another process from the integrated `release/1.2.1`; the clone holding the script is at `2a023ef9` plus this commit. Python is `sdk/python/src` with `Cluster("<m1>:7400", api_key=...)`; the CLI is `nca --context vcert --json cert ...`; HTTP is `https://<m1>:7400/v3/certificates` with `Authorization: Bearer` and `X-NCA-API-Version: 3`. Evidence: `assets/VCERT-001/results.json`, `assets/VCERT-001/transcript.txt` (the whole run; full output in `assets/vcert-more/`).

Method for "the same certificate each time": Python made the first add; the CLI and HTTP then re-added the identical files (answers compared, HTTP status 200). List and get were compared on the stored certificate. For removal, Python removed it (proved by `get` then `NotFoundError`), then the certificate was re-added twice, once removed through the CLI and once through HTTP, and each removed again. Fields compared: `id, domains, issuer, key_type, not_before, expires_at, created_at, routes` (Python datetimes converted to milliseconds).

## Observations

| Observation | Expected | Observed | Verdict |
|---|---|---|---|
| add | equal objects from the three | equal on all 8 fields; id `bcac3f129654` = first 12 hex of the leaf SHA-256 | pass |
| list | same entry and same id set | equal | pass |
| get | equal objects | equal | pass |
| get of an unknown id | kind `not_found`, no path, from all three | `NotFoundError`/`not_found`/none; CLI `not_found`/none; HTTP 404 `not_found`/none | pass |
| remove | Python removes; CLI and HTTP answer `{"removed": true}` then `{"removed": false}` | as expected | pass |
| error: wrong password | kind `invalid`, path `password` from all three | python `invalid`/`password`; cli `invalid`/`password`; http 400 `invalid`/`password` | pass |
| error: removal conflict (route `app.vcert.test/` depends on it) | kind `conflict` from all three, same path | python `ConflictError`/`conflict`/409/no path; cli `conflict`/no path; http 409 `conflict`/no path, `details.routes ["app.vcert.test/"]` | pass |
| error: missing password (encrypted PKCS#8, no password) | kind `invalid`, path `password` from all three | python `invalid`/`password` (400); http 400 `invalid`/`password`, "file 3 is encrypted: a password is required"; **cli `invalid`, no path**, message "no certificate password on stdin" (stdin empty) | **fail** |

## The failure

The CLI, run with stdin not a terminal and empty, does not surface the daemon's error. It reads the password from stdin (the plan's flow), finds none and raises its own `invalid` with no `path`. The daemon, Python and HTTP agree. I judge it a CLI behaviour that departs from "equal path", not a harness limit: the harness passed an empty stdin, the situation the criterion names. Whether it is a defect depends on whether the criterion means the CLI's prompt flow.

## Not observed

- The HTTP status of Python's add (the SDK returns the object only).
- Python's `remove` answer is `None`; the removed-true/false comparison is CLI against HTTP only.
- Message text parity is recorded as info only (the CLI appends the request id and, on conflict, the routes and a `--force` hint).

## Retest after fix attempt 1 (binary eae440ee)

- Date: 2026-12-13, run 11:01:24 to 11:05:04 UTC (219.4 s; 12:01 to 12:05 local). Binary `nca 1.2.1` built from `eae440ee` (includes PR #79 and PR #80). Harness: `scripts/live/vcert_more.py`, `scripts/live/vcert_more.sh` unchanged.
- Command: `python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca /home/dev/nca121/out/vcert-more-run3` (prefix `nca-vcertb`, subnet `172.31.241.0/24`, defaults of the script). Run once, in parallel with the `vcert.py` run on its own prefix and subnet. A first bring-up attempt at 11:59 local time (10:59 UTC) crashed before any observation was made (the host's inotify instance limit was exhausted by another session's containers; `vcert.sh up` failed at the m1 systemd boot); it is not counted as a run, and the limit was raised before the run below.
- Host load (`uptime`) at the start: 13.41, 10.97, 8.98 (1, 5, 15 min); at the end: 6.93, 11.36, 9.78.
- Evidence: `assets/VCERT-00N/retest-1/` (`results.json` for the whole run: 48 observations, 1 setup, 13 VCERT-001, 20 VCERT-004, 14 VCERT-005; `transcript.txt`, `pki.txt`, `search.json`). Scanned before commit for the private-key PEM marker, join tokens, passwords and the API key: none present.

**Result: 10 pass, 0 fail, 3 informational** for VCERT-001's live part (first run: 9 pass, 1 fail, 3 informational).

Method as in the first run (above): Python add, CLI and HTTP identical re-add, then list, get, remove, and the error kinds; fields compared `id, domains, issuer, key_type, not_before, expires_at, created_at, routes`.

The previously failing observation, missing password (encrypted PKCS#8, no password given, CLI stdin empty):

| Interface | Expected | Observed | Verdict |
|---|---|---|---|
| Python SDK | kind `invalid`, path `password` | `ValidationError`, kind `invalid`, HTTP 400, path `password`, message "file 3 is encrypted: a password is required" | pass |
| `nca cert add --json` | kind `invalid`, path `password` | rc 1, kind `invalid`, path `password`, message "file 3 is encrypted: a password is required (request req_83fc936dcf954eb086f63fa50ebb85f7)" | pass |
| HTTP `POST /v3/certificates` | kind `invalid`, path `password` | 400, kind `invalid`, path `password`, "file 3 is encrypted: a password is required" | pass |

All 13 observations in order:

| # | Observation | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | add: Python, CLI and HTTP answers equal (Python first add, CLI and HTTP identical re-add) | equal on ('id', 'domains', 'issuer', 'key_type', 'not_before', 'expires_at', 'created_at', 'routes'); CLI rc 0; HTTP 200 | python {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'expires_at': 1823079753000, 'created_at': 1797159754262, 'routes': []}; cli rc 0 {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000,... | pass |
| 2 | add: the answer's id is the first 12 hex of the leaf SHA-256 | 77ae6a95292b | 77ae6a95292b | pass |
| 3 | list: the same certificate and the same set of ids from all three | equal entries on ('id', 'domains', 'issuer', 'key_type', 'not_before', 'expires_at', 'created_at', 'routes'); equal id sets | python {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'expires_at': 1823079753000, 'created_at': 1797159754262, 'routes': []}; cli {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'exp... | pass |
| 4 | get: equal objects | equal on ('id', 'domains', 'issuer', 'key_type', 'not_before', 'expires_at', 'created_at', 'routes') | python {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'expires_at': 1823079753000, 'created_at': 1797159754262, 'routes': []}; cli {'id': '77ae6a95292b', 'domains': ['cmp.vcert.test', 'cmp2.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'exp... | pass |
| 5 | remove: Python removes it (get is then not_found) | remove returns, then NotFoundError | remove error None; get after: NotFoundError | pass |
| 6 | remove: CLI and HTTP answer {removed: true}, then {removed: false} | {"removed": true} then {"removed": false} from both | cli {'removed': True} then {'removed': False}; http 200 {'removed': True} then 200 {'removed': False} | pass |
| 7 | error: missing password: kind and path equal across Python, CLI and HTTP | kind invalid and path password from all three | python ('ValidationError', 'invalid', 400, 'password') / cli (1, 'invalid', 'password', 'file 3 is encrypted: a password is required (request req_83fc936dcf954eb086f63fa50ebb85f7)') / http (400, 'invalid', 'password', 'file 3 is encrypted: a password is required') | pass |
| 8 | error: missing password: messages (info) | the plan's message | python 'file 3 is encrypted: a password is required' / cli 'file 3 is encrypted: a password is required (request req_83fc936dcf954eb086f63fa50ebb85f7)' / http 'file 3 is encrypted: a password is required' | info |
| 9 | error: wrong password: kind and path equal across Python, CLI and HTTP | kind invalid and path password from all three | python ('ValidationError', 'invalid', 400, 'password') / cli (1, 'invalid', 'password', 'wrong password for file 3 (request req_eb30fe360a9f43f0a9a1d1e1a70925f5)') / http (400, 'invalid', 'password', 'wrong password for file 3') | pass |
| 10 | error: wrong password: messages (info) | the plan's message | python 'wrong password for file 3' / cli 'wrong password for file 3 (request req_eb30fe360a9f43f0a9a1d1e1a70925f5)' / http 'wrong password for file 3' | info |
| 11 | error: get of an unknown id: kind and path equal | not_found, no path, from all three | python ('NotFoundError', 'not_found', None); cli not_found None; http 404 not_found None | pass |
| 12 | error: removal conflict: kind and path equal across Python, CLI and HTTP | conflict, same path (none), from all three | python ('ConflictError', 'conflict', 409, None); cli rc 1 conflict None; http 409 conflict None details {'routes': ['app.vcert.test/']} | pass |
| 13 | error: removal conflict: messages (info) | names the routes | python 'certificate 80d99a64669c is the only stored certificate for routes app.vcert.test/; they would fall back to ACME: remove with force to do it anyway' / cli 'certificate 80d99a64669c is the only stored certificate for routes app.vcert.test/; they would fall back to ACME: remove with force to do it anyway (request req_6118a66825b04e6b84b82b2c9a14e09e); routes: app.vcert.test/; pass --force to... | info |

## What changed against the first run

The CLI's missing-password answer changed from `invalid` with no path and its own message "no certificate password on stdin" to the daemon's `invalid` at path `password` with the daemon's message (plus the request id the CLI appends); the observation passes and the other 9 pass observations and the 3 informational (message) rows are as before. Python and HTTP did not change.
