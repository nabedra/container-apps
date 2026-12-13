# VCERT-004, live part: the key is write-only, access follows the table

## What was run

```
LIVE_PREFIX=nca-vcertb LIVE_SUBNET_PREFIX=172.31.241 \
  python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca <output dir>
```

Binary `nca 1.2.1 (admin API v3)`, three Docker machines (m1 controller and ingress, m2 worker with `--ingress`, m3 worker without), one run. A P-256 leaf for `app.vcert.test` with a known key was uploaded as a password-protected PFX (cryptography's default AES-256 PKCS#12 encryption, accepted), and a route `app.vcert.test` was deployed; handshakes to m1 and m2 returned the leaf. Evidence: `assets/VCERT-004/` (`results.json`, `transcript.txt`, `search.json`, `control-rerun.json`); the whole run is in `assets/vcert-more/`.

## Search

Needles: the PKCS#8 PEM body with newlines removed; 24-character chunks of it from offset 56 (so a re-wrapped PEM is found and the constant P-256 header is skipped); the PKCS#8 DER; the 32-byte private scalar; the PFX password; the password of an encrypted key used for VCERT-001. Sources (`search.json` lists each, with size and hits, never content): all 32 admin API answers kept during the run (CLI and HTTP raw text; Python results as `repr` of the decoded object or error, not wire bytes), including add, list, get, remove and the 409 conflict body; the event stream from cursor 0 (one fetch before the partition step); per machine `docker logs`, `journalctl -u nca -o verbose`, the whole journal, `nca events --daemon`, the logs of every inner container (Caddy, CoreDNS, workloads) and any file under `/var/log`; `GET :2019/config` on m1 and m2 (2104 bytes each); the Caddy autosave file on m1 and m2 (2103 bytes each); the serialized view (`GET /peer/v1/view` called with m2's and m3's own peer credentials); every file of `/var/lib/nca` of each machine (excluding `volumes/`), among them `state.db`, `local.db`, their WAL files and `raft.db`; and a backup archive (897,088 bytes).

| Observation | Expected | Observed | Verdict |
|---|---|---|---|
| search | hits only in `certs/<id>/key.pem` on m1 and m2 | hits in exactly `m1:/var/lib/nca/caddy/certs/94549f2b7f9f/key.pem` and the same path on m2, by the line-chunk needle (the file is wrapped PEM). No hit for the password, DER, scalar or whole body anywhere else | pass |
| modes | 0600 file in 0700 directory | m1 and m2: file `0o600`, directory `0o700` | pass |
| m3 | no key, no certs directory | none in the tree copy; `find` for `key.pem` under `/var/lib`, `/etc`, `/root` empty | pass |
| control: planted copies are found | every needle found | **first run: fail**, the whole-body needle was missing because the planted PEM was wrapped (no one-line plant; a harness bug). Offline rerun with a fresh key (`--control-only`, `control-rerun.json`): every needle found in the planted files, including the re-wrapped PEM | fail in the run; pass on the offline rerun, which did not use the cluster's key |

## Access table (four routes: list, get, add, remove-of-unknown-id)

| Credential | Expected | Observed | Verdict |
|---|---|---|---|
| admin | 200, 200, 200 or 201, 200 | 200, 200, 200, 200 | pass |
| read | 200, 200, 403, 403 | 200, 200, 403, 403 | pass |
| deploy (allowlist `app/vcertmore`) | 403 x4 | 403 x4 | pass |
| infrastructure | 403 x4 | 403 x4 | pass |
| join token (worker) | 403 x4 | 403 x4 | pass |
| custom role `certificates.read` | 200 on list and get | not observed: `POST /v3/tokens` with scope `certificates.read` answered 400 `invalid` "scope: unknown variant `certificates.read`, expected one of `deploy`, `admin`, `read`, `infrastructure`, `join-as-worker`, `join-as-controller`" | not observed |
| responder attempt credential | 403 x4 | not observed: no way found to mint one on a running cluster | not observed |

## Peer key route `POST /peer/v1/ingress-certificate-keys`

The machines' own client certificate and key were read from each machine's `local.db` and used over mTLS against m1 (the only voter) with header `x-nca-daemon-version: 1.2.1`.

| Call | Expected | Observed | Verdict |
|---|---|---|---|
| m3 (non-ingress), the selected ID | 403, no key | 403, 132 bytes, no key | pass |
| m2 (ingress), an unselected stored ID | 403, no key | 403, "certificate ... is not selected by a route of this machine", no key | pass |
| m2, one selected plus one unselected ID | 403, no key | 403, no key | pass |
| control: m2, its selected ID | 200 and the key | 200, key equals the uploaded key | pass |

## Not observed or limited

Custom role key and responder attempt credential (above). The in-process test covers the peer route's committed-state rule; the "not in committed state" case was not tried live. Request bodies were not searched, only answers. The conflict body search uses the HTTP raw text and the CLI raw text.

## Retest after fix attempt 1 (binary eae440ee)

- Date: 2026-12-13, run 11:01:24 to 11:05:04 UTC (219.4 s; 12:01 to 12:05 local). Binary `nca 1.2.1` built from `eae440ee` (includes PR #79 and PR #80). Harness: `scripts/live/vcert_more.py`, `scripts/live/vcert_more.sh` unchanged.
- Command: `python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca /home/dev/nca121/out/vcert-more-run3` (prefix `nca-vcertb`, subnet `172.31.241.0/24`, defaults of the script). Run once, in parallel with the `vcert.py` run on its own prefix and subnet. A first bring-up attempt at 11:59 local time (10:59 UTC) crashed before any observation was made (the host's inotify instance limit was exhausted by another session's containers; `vcert.sh up` failed at the m1 systemd boot); it is not counted as a run, and the limit was raised before the run below.
- Host load (`uptime`) at the start: 13.41, 10.97, 8.98 (1, 5, 15 min); at the end: 6.93, 11.36, 9.78.
- Evidence: `assets/VCERT-00N/retest-1/` (`results.json` for the whole run: 48 observations, 1 setup, 13 VCERT-001, 20 VCERT-004, 14 VCERT-005; `transcript.txt`, `pki.txt`, `search.json`). Scanned before commit for the private-key PEM marker, join tokens, passwords and the API key: none present.

**Result: 17 pass, 0 fail, 3 informational (2 of them not observed)** for VCERT-004's live part (first run: 16 pass, 1 fail, 3 informational; the failure was the search control, which passed only on an offline rerun).

Method as in the first run (above): P-256 leaf for `app.vcert.test` uploaded as a password-protected PFX (id `80d99a64669c`), route deployed, handshakes to m1 and m2 returned the leaf; then the search over all sources, the access table, the peer key route.

Not observed (same two as in the first run, spelled out): custom role `certificates.read`: `POST /v3/tokens` with scope `certificates.read` answered 400 `invalid` ("scope: unknown variant `certificates.read`, expected one of `deploy`, `admin`, `read`, `infrastructure`, `join-as-worker`, `join-as-controller`"), so no such key; responder attempt credential: no way to mint one on a running cluster. Informational: what was searched (32 admin API answers, the event stream, 14 daemon logs, `GET :2019/config` 2104 bytes on both ingress machines, autosave 2103 bytes, `state.db`/`local.db` of three machines, a 897,088-byte backup, the peer view).

All 20 observations in order (the search row is cut at 400 characters; the full text is in `assets/VCERT-004/retest-1/results.json`):

| # | Observation | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | upload of the password-protected PFX | stored with id 80d99a64669c | {'id': '80d99a64669c', 'domains': ['app.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'expires_at': 1823079753000, 'created_at': 1797159754515, 'routes': ['app.vcert.test/']} | pass |
| 2 | handshake to m1 and m2 returns the uploaded leaf | leaf 80d99a64669ccc50 | served at both: True | pass |
| 3 | control: the search finds planted copies of the key (PEM, DER, re-wrapped PEM, passwords) | every needle found in a planted file | found ['PFX password', 'encrypted-key password', 'key DER bytes (PKCS#8)', 'key base64 body (PKCS#8 PEM, newlines removed)', 'key base64 line chunks (24 characters from offset 56)', 'private scalar (32 bytes)']; missing [] | pass |
| 4 | backup archive taken | rc 0 and a file | rc 0, 897088 bytes | pass |
| 5 | the key (base64, DER, scalar) and the passwords are found only in certs/<id>/key.pem on m1 and m2 | hits only in ['m1:/var/lib/nca/caddy/certs/80d99a64669c/key.pem', 'm2:/var/lib/nca/caddy/certs/80d99a64669c/key.pem'] | hits in ['m1:/var/lib/nca/caddy/certs/80d99a64669c/key.pem', 'm2:/var/lib/nca/caddy/certs/80d99a64669c/key.pem']; needles per hit [('m1:/var/lib/nca/caddy/certs/80d99a64669c/key.pem', ['key base64 line chunks (24 characters from offset 56)']), ('m2:/var/lib/nca/caddy/certs/80d99a64669c/key.pem', ['key base64 line chunks (24 characters from offset 56)'])] | pass |
| 6 | what was searched (info) | Caddy config and autosave non-empty on m1 and m2 | {"admin API answers": 32, "event stream": 1, "daemon logs": 14, "GET :2019/config": [2104, 2104], "autosave": [2103, 2103], "state.db/local.db": [["m1:/var/lib/nca/local.db", "m1:/var/lib/nca/state.db", "m2:/var/lib/nca/local.db", "m2:/var/lib/nca/state.db", "m3:/var/lib/nca/local.db", "m3:/var/lib/nca/state.db"]], "backup": true, "view": "GET /peer/v1/view with m3's peer credentials"} | info |
| 7 | m1: key.pem mode 0600 inside a 0700 directory | ('0o600', 'file') in ('0o700', 'dir') | file ('0o600', 'file'), directory ('0o700', 'dir') | pass |
| 8 | m2: key.pem mode 0600 inside a 0700 directory | ('0o600', 'file') in ('0o700', 'dir') | file ('0o600', 'file'), directory ('0o700', 'dir') | pass |
| 9 | m3 (no ingress): no certs directory, no key.pem | no file | tree []; find [] | pass |
| 10 | access: admin credential: list, get, add, remove statuses | (200, 200, 200, 200) (admin and read: success is 200 or 201) | (200, 200, 200, 200) | pass |
| 11 | access: read credential: list, get, add, remove statuses | (200, 200, 403, 403) (admin and read: success is 200 or 201) | (200, 200, 403, 403) | pass |
| 12 | access: deploy credential: list, get, add, remove statuses | (403, 403, 403, 403) (admin and read: success is 200 or 201) | (403, 403, 403, 403) | pass |
| 13 | access: infrastructure credential: list, get, add, remove statuses | (403, 403, 403, 403) (admin and read: success is 200 or 201) | (403, 403, 403, 403) | pass |
| 14 | access: join token credential: list, get, add, remove statuses | (403, 403, 403, 403) (admin and read: success is 200 or 201) | (403, 403, 403, 403) | pass |
| 15 | access: custom role certificates.read key | a key can be minted (if /v3 allows it), else not observed | POST /v3/tokens scope certificates.read -> 400 {"error": {"code": "invalid", "message": "scope: unknown variant `certificates.read`, expected one of `deploy`, `admin`, `read`, `infrastructure`, `join-as-worker`, `join-as-controller`", "path": "sco; not observed (no key minted) | info |
| 16 | access: responder attempt credential | 403 on all four, if one can be minted | not observed: no way to mint a responder attempt credential on a running cluster | info |
| 17 | peer key route: non-ingress machine m3, the selected ID | 403 and no key in the body | 403, 132 bytes, key in body: False | pass |
| 18 | peer key route: ingress machine m2, an unselected ID | 403 and no key in the body | 403, 166 bytes, key in body: False | pass |
| 19 | peer key route: ingress machine m2, one selected plus one unselected ID | 403 and no key in the body | 403, 166 bytes, key in body: False | pass |
| 20 | control: m2's request for its selected ID returns the key | 200 and the uploaded key | 200, key equals the uploaded key: True | pass |

## What changed against the first run

The search control now passes inside the live run (all six needles found in the planted files, including the whole-body needle that the first run's harness bug missed), so no offline rerun is needed; the search found the key only in `certs/80d99a64669c/key.pem` on m1 and m2 (the same pattern as before, a different id because the leaf is fresh). Modes, m3, access table and peer key route are unchanged. Still not observed: the two items above. The fix of VCERT-001 did not change anything here.
