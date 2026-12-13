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
