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
