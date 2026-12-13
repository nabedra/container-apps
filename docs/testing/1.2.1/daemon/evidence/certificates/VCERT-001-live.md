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
