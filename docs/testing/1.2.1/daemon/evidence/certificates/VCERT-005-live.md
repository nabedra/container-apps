# VCERT-005, live part: expiry never changes what serves; partition, restart and restore

Covers the live sentences of the pass criteria. The five expiry events, their exactly-once property across leader change and restart, and `days_left` are covered by the fixed in-process test `expiry_events` and are not observed here.

## What was run

```
LIVE_PREFIX=nca-vcertb LIVE_SUBNET_PREFIX=172.31.241 \
  python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca <output dir>
```

Binary `nca 1.2.1 (admin API v3)`. One run, three machines (m1 controller and ingress, m2 worker with `--ingress`, m3 worker without), then a fourth fresh machine m4 for the restore. Evidence: `assets/VCERT-005/` (`results.json`, `transcript.txt`); the whole run is in `assets/vcert-more/`.

## Observations

| Observation | Expected | Observed | Verdict |
|---|---|---|---|
| control: before the upload the handshake does not return the two-minute leaf | not that fingerprint | m1 and m2: no leaf returned (handshake error) | pass |
| two-minute certificate | accepted, served | added with `expires_at - created_at` = 119.8 s; m1 and m2 returned its leaf | pass |
| after `expires_at` | handshake still returns the leaf, `nca cert list` still holds it | 10 s after `expires_at`: both ingress machines returned leaf `4dabb32198110296`; Python list and `nca cert list` both held `4dabb3219811` | pass |
| m2 cut off from the only voter | no traffic to m1 | an `nft` table inside m2 dropped input from and output to m1; a request from m2 to m1:7400 timed out (curl rc 28) | pass |
| daemon of m2 restarted | new daemon | `nca restart` on m2, main PID 315 to 750 | pass |
| handshakes to m2 while cut and restarted | return the uploaded leaf | 15 handshakes over 75 s after the restart, all returned `94549f2b7f9f8281` | pass |
| backup, restore into a fresh machine | restore works | `nca init --restore` with the restore authority on a fresh m4: rc 0; m4 returned the same leaf for `app.vcert.test` | pass |
| join an ingress machine to the restored cluster | same fingerprint | m2 purged, reinstalled and joined m4's cluster with `--ingress`; its handshake returned `94549f2b7f9f8281` again | pass |

The backup for the restore was taken after force-removing the expired certificate; the PFX leaf was stored.

## Limits of these observations

- The proxy containers on m2 were not restarted by the daemon restart (`Up 11 seconds` before, `Up About a minute` after). The unbroken service therefore shows that the running proxy kept serving, not that the restarted daemon rebuilt it from the sealed key cache. The cache read-back was not observed.
- The control "before the upload the same handshake does not return that fingerprint" was taken for the two-minute leaf only. For the `app.vcert.test` leaf (cut, restart, restore) no pre-upload handshake was taken; the leaf is generated fresh, so its fingerprint cannot have been served earlier.
- No `certificate.expired` event was looked for live; the plan settles that this is covered by the controlled-clock test.
- Restore used m4 as the restored controller; m2 was the joined ingress machine. The old cluster's m1 was still up at that time.

## Retest after fix attempt 1 (binary eae440ee)

- Date: 2026-12-13, run 11:01:24 to 11:05:04 UTC (219.4 s; 12:01 to 12:05 local). Binary `nca 1.2.1` built from `eae440ee` (includes PR #79 and PR #80). Harness: `scripts/live/vcert_more.py`, `scripts/live/vcert_more.sh` unchanged.
- Command: `python3 scripts/live/vcert_more.py /home/dev/nca121/live/daemon/target/release/nca /home/dev/nca121/out/vcert-more-run3` (prefix `nca-vcertb`, subnet `172.31.241.0/24`, defaults of the script). Run once, in parallel with the `vcert.py` run on its own prefix and subnet. A first bring-up attempt at 11:59 local time (10:59 UTC) crashed before any observation was made (the host's inotify instance limit was exhausted by another session's containers; `vcert.sh up` failed at the m1 systemd boot); it is not counted as a run, and the limit was raised before the run below.
- Host load (`uptime`) at the start: 13.41, 10.97, 8.98 (1, 5, 15 min); at the end: 6.93, 11.36, 9.78.
- Evidence: `assets/VCERT-00N/retest-1/` (`results.json` for the whole run: 48 observations, 1 setup, 13 VCERT-001, 20 VCERT-004, 14 VCERT-005; `transcript.txt`, `pki.txt`, `search.json`). Scanned before commit for the private-key PEM marker, join tokens, passwords and the API key: none present.

**Result: 12 pass, 0 fail, 2 informational, 0 not observed** (first run: 12 pass, 0 fail, 2 informational).

Method as in the first run (above): a two-minute certificate, a P-256 leaf for `app.vcert.test`, m2 cut off from m1 with an `nft` table and its daemon restarted, a backup restored into a fresh machine m4, m2 joined to the restored cluster.

All 14 observations in order:

| # | Observation | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | control: before the upload the handshake does not return the two-minute leaf | fingerprint other than 08711f74d4ecb34f | m1 -, m2 - | pass |
| 2 | two-minute certificate added | accepted | {'id': '08711f74d4ec', 'domains': ['exp.vcert.test'], 'issuer': 'NCA vcert test', 'key_type': 'ecdsa-p256', 'not_before': 1797156153000, 'expires_at': 1797159873000, 'created_at': 1797159753237, 'routes': ['exp.vcert.test/']} | pass |
| 3 | before expires_at the handshake returns the uploaded leaf | leaf 08711f74d4ecb34f at m1 and m2 | served: True | pass |
| 4 | before the cut m2 returns the uploaded leaf | leaf 80d99a64669ccc50 | ['80d99a64669ccc50', '80d99a64669ccc50'] | pass |
| 5 | m2 is cut off from the only voter m1 | nft rule loaded, a request from m2 to m1:7400 fails | nft rc 0 b''; curl rc 28 | pass |
| 6 | the daemon of m2 restarted | a new main PID | pid 322 -> 753; restart rc 0 | pass |
| 7 | m2 keeps returning the uploaded leaf with no voter reachable, after the daemon restart | every handshake over 75 s returns 80d99a64669ccc50 | 15 handshakes, matching 15, other [] | pass |
| 8 | the proxy container on m2 across the restart (info) | recorded | before: '68931bd9b6fb caddy:2.10.2 Up 14 seconds\n402edd18338e coredns/coredns:1.13.1 Up 15 seconds'; after: '68931bd9b6fb caddy:2.10.2 Up About a minute\n402edd18338e coredns/coredns:1.13.1 Up About a minute' | info |
| 9 | after the cut is lifted m2 is active again (info) | 3 active machines | True | info |
| 10 | a certificate past its expires_at is still returned by a handshake and nca cert list holds it | handshake returns 08711f74d4ecb34f on m1 and m2, 08711f74d4ec in the list, at least 10 s after expires_at | 10 s after expires_at: handshakes ['08711f74d4ecb34f', '08711f74d4ecb34f']; python list holds it True; nca cert list holds it True | pass |
| 11 | restore into a fresh machine (new cluster) | init --restore succeeds | rc 0 b' is saved as context "restored" (https://172.31.241.14:7400), now the current context; copy it to other machines with `nca context add restored --endpoint https://172.31.241.14:7400 --api-key-stdin`.\n' | pass |
| 12 | the restored controller serves the covered route with the same fingerprint | leaf 80d99a64669ccc50 | served: True | pass |
| 13 | m2 joins the restored cluster as an ingress machine | join succeeds | rc 0 b'' | pass |
| 14 | the joined ingress machine returns the same leaf for the covered route after restore | leaf 80d99a64669ccc50 | served: True (80d99a64669ccc50 ) | pass |

## What changed against the first run

No observation changed verdict. Differences in numbers only: the main PID of m2 went from 322 to 753 (first run 315 to 750); 15 handshakes over 75 s all returned `80d99a64669ccc50` (the leaf is fresh in each run). The limits of the first run stand unchanged: the proxy containers on m2 were not restarted by the daemon restart (`Up 14 seconds` before, `Up About a minute` after), so the sealed key cache read-back was not observed; no `certificate.expired` event was looked for live.
