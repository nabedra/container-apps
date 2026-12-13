# VCERT-003: A renewal is served within ten seconds and removal protects dependent routes

**Verdict: PASS.** No fix attempt was needed. Both live runs passed every observation: the first on `2a023ef9`, the [retest](#retest-after-fix-attempt-1-binary-eae440ee) on `eae440ee`. The fixed test `renewal_and_removal` in `daemon/tests/v3_certificates.rs` passes too. In the retest the renewed leaf was served 0.17 s after the add answer on both ingress machines, with 2 failed requests of 1200 around the renewal against 3 of 1200 around the control.

**First run: PASS** (13 pass, 2 informational, 0 fail). VCERT-003 ran on the state VCERT-002 left (see that record, which failed on the internal route in that run).

- Date: 2026-12-13 (run 10:32:49 to 10:35:13 UTC, 144 s).
- Binary: `nca 1.2.1` built from commit `2a023ef9` (release/1.2.1), `daemon/target/release/nca`, unchanged. Harness: `scripts/live/vcert.py` and `scripts/live/vcert.sh` at the same commit, not modified.
- Command: `python3 scripts/live/vcert.py /home/dev/nca121/live/daemon/target/release/nca /home/dev/nca121/out/vcert-run1` (prefix `nca-vcert`, subnet `172.31.240.0/24`). One VCERT-002 followed by VCERT-003 run on one cluster; this is the only full run (no harness fix was needed, so there was no second run).
- Machines (Docker containers, each running its own systemd and inner Docker): `m1` 172.31.240.11 controller/voter with ingress (`nca init`); `m2` 172.31.240.12 worker with `--ingress`; `m3` 172.31.240.13 worker without ingress. Observed through `nca machines`: m1 controller ingress true, m2 worker ingress true, m3 worker ingress false.
- Workload: app `vcertweb`, 2 pods (busybox httpd), six routes: `exact.vcert.test` and `app.vcert.test` and `deep.sub.vcert.test` and `uncovered.other.test` with `https=True`, `internal.vcert.test` with `https="internal"`, `plain.vcert.test` with `https=False`.
- Evidence files: `assets/VCERT-00N/results.json` (82 observations: 2 setup, 65 VCERT-002, 15 VCERT-003), `transcript.txt` (every command, API answer and observation with UTC time), `pki.txt` (names, expiry, SHA-256 of each generated leaf), `machines.log` (machine setup), `stdout.txt`. The per-request log of the load (3401 lines) is summarized in `assets/VCERT-003/request-summary.txt`. Scanned before commit for the private-key PEM marker, for join tokens and for the API key: none present (the harness also deletes any output file that holds one).

## Observations, in order

Load: 20 requests per second to `app.vcert.test` through each of m1 and m2, each request on a fresh TLS connection recording the leaf it saw, for 85.1 s (1701 requests through m1, 1700 through m2, 3401 in all). The renewal is the add of a new leaf for exactly the names of Q (`app.vcert.test`, `q-only.vcert.test`) at +25.0 s (10:34:05.003); the control is a deploy of an unrelated route (app `vcertctl`, `ctl.vcert.test`, `https=False`) answered at +64.5 s (10:34:44.514). Windows are 15 s before to 15 s after the answer.

| # | Observation | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | renewal of Q under load: nca cert add later-renewed | answer with id 4c3449379452 (covers ['app.vcert.test', 'q-only.vcert.test']) | rc 0, id 4c3449379452, replaced ['4eb182ecd8d8'], routes ['app.vcert.test/'] | pass |
| 2 | load: duration and rate | a load of at least 60 s at 20 requests per second through each ingress machine | 85.1 s; requests per ingress {'m1': 1701, 'm2': 1700}; 40.0 per second in all | pass |
| 3 | renewal: each ingress returns the new leaf within 10 s | each ingress machine first returns the new leaf at most 10 s after the add answer | m1: +0.21 s after the add answer; m2: +0.16 s after the add answer | pass |
| 4 | renewal: replaced and list | replaced lists 4eb182ecd8d8; nca cert list no longer holds it | replaced ['4eb182ecd8d8']; list ['4c3449379452', '6f0f23596d19', 'd2a343e94a6b', 'da3581ec06f8'] | pass |
| 5 | renewal vs control: failed requests in the 30 s windows | failed requests in the 30 s around the renewal <= those in the 30 s around the control | renewal window 1 of 1200; control window 3 of 1200; control deploy rc 0 | pass |
| 6 | add a covering wildcard (different name set): nca cert add wildcard-two | answer with id c9aee9a815f7 (covers ['*.vcert.test']) | rc 0, id c9aee9a815f7, replaced [], routes [] | pass |
| 7 | specific certificate survives a covering wildcard | specific certificate 6f0f23596d19 still stored and served for exact.vcert.test | listed True; replaced []; served ['6f0f23596d19', '6f0f23596d19'] | pass |
| 8 | identical re-add | 200, the same ID, no new event | status 200, id c9aee9a815f7, new events [] | pass |
| 9 | identical re-add through the CLI | id c9aee9a815f7 | rc 0, id c9aee9a815f7 | info |
| 10 | add the unrelated specific certificate: nca cert add unrelated | answer with id 6e1ca0f6466e (covers ['uncovered.other.test']) | rc 0, id 6e1ca0f6466e, replaced [], routes ['uncovered.other.test/'] | pass |
| 11 | removal of the only covering certificate is refused | 409 conflict with details.routes ['uncovered.other.test/'] | 409 conflict details.routes ['uncovered.other.test/'] | pass |
| 12 | refused removal leaves the certificate served | the certificate is still stored and served by both ingress machines | served ['6e1ca0f6466e', '6e1ca0f6466e']; stored True | pass |
| 13 | refused removal through the CLI | a nonzero exit naming the conflict | rc 1, {"error":{"code":"conflict","message":"certificate 6e1ca0f6466e is the only stored certificate for routes uncovered.other.test/; they would fall back to ACME: r | info |
| 14 | forced removal | 200 {"removed": true} | 200 {'removed': True} | pass |
| 15 | second removal | 200 {"removed": false} | 200 {'removed': False} | pass |

Request log summary for the load: `assets/VCERT-003/request-summary.txt`. Renewal: first request seeing the new leaf `4c3449379452` was 10:34:05.117 on m2 (0.11 s after the add answer) and 10:34:05.166 on m1 (0.16 s after); the harness measures the end of the request, giving the +0.16 s and +0.21 s above. Requests per second were 40 in every second of both windows. Failed requests: 1 of 1200 in the renewal window (start 10:34:05.116 through m1, 0.11 s after the add answer, empty reply on a connection that had been given the old leaf), 3 of 1200 in the control window (10:34:39.716 m1, 10:34:44.616 m1, 10:34:44.617 m2); whole run 4 of 3401, all four an empty reply (harness error `IndexError` on parsing the status line: the reply was empty). No request got a wrong status, and the largest latency of the run was 146 ms.

## What failed

Nothing failed in this record. The two informational rows record that the identical re-add through the CLI returned the same ID with rc 0, and that the refused removal through the CLI exits with rc 1 and an error whose code is `conflict` (message: `certificate 6e1ca0f6466e is the only stored certificate for routes uncovered.other.test/; they would fall back to ACME`).

## Not observed or limited

- "Through one proxy load of the same class as adding a route" is not observed directly; only the 10-second bound and the leaf switch time (0.1 to 0.2 s) are.
- The event `certificate.added` was seen for the first add of the wildcard in VCERT-002 (`events ['certificate.added']`); that the renewal emits `certificate.added` plus `certificate.removed` for the replaced one was not asserted by the harness. The identical re-add produced no new event (checked through the API call; the CLI re-add is informational and its events were not read).
- The removal/force steps use the unrelated certificate for `uncovered.other.test`, a route that has no other covering certificate; the removal of a certificate whose route list is wider was not exercised.
- The two later claims "the certificate is still served" and "force removes it" are observed on both ingress machines (served) and on the API answers (`removed: true`, then `removed: false`); what the two ingress machines serve after the forced removal (ACME fallback) was not observed.

## Harness fixes between run 1 and run 2

None. There was no run 2.

## Retest after fix attempt 1 (binary eae440ee)

- Date: 2026-12-13, run 11:01:24 to 11:04:15 UTC (170.5 s; 12:01 to 12:04 local). Binary `nca 1.2.1` built from `eae440ee` (includes PR #79 and PR #80). Harness: `scripts/live/vcert.py`, `scripts/live/vcert.sh` unchanged.
- Command: `python3 scripts/live/vcert.py /home/dev/nca121/live/daemon/target/release/nca /home/dev/nca121/out/vcert-run3` (prefix `nca-vcert`, subnet `172.31.240.0/24`, defaults of the script). Run once. A first bring-up attempt at 11:59 local time (10:59 UTC) crashed before any observation was made (the host's inotify instance limit was exhausted by another session's containers; `vcert.sh up` failed at the m1 systemd boot); it is not counted as a run, and the limit was raised before the run below.
- Host load (`uptime`) at the start: 13.41, 10.97, 8.98 (1, 5, 15 min); at the end: 12.56, 12.96, 10.18. Another session ran unrelated clusters on the same host during the run.
- Same three machines and workload as the first run (m1 controller with ingress, m2 worker with `--ingress`, m3 worker without; six routes; internal route `internal.vcert.test`).
- Evidence: `assets/VCERT-00N/retest-1/` (`results.json`: 82 observations, 2 setup, 65 VCERT-002, 15 VCERT-003; `transcript.txt`, `pki.txt`, `machines.log`; `assets/VCERT-003/retest-1/request-summary.txt`). Scanned before commit for the private-key PEM marker, join tokens and the API key: none present.

**Result: 13 pass, 0 fail, 2 informational** (first run: 13 pass, 0 fail, 2 informational). Same load as before: 20 requests per second to `app.vcert.test` through each of m1 and m2, 85.1 s, 3402 requests (1701 through each machine). The renewal is the add of a new leaf for the names of Q at +25.2 s (answer 11:03:09.172); the control is a deploy of an unrelated route answered at +60.2 s (11:03:44.192). Windows are 15 s before to 15 s after the answer.

Timings and failed requests:

| Measure | First run | Retest |
|---|---|---|
| m1 first returns the new leaf, after the add answer | +0.21 s | +0.17 s (11:03:09.295 start of the request) |
| m2 first returns the new leaf, after the add answer | +0.16 s | +0.17 s (11:03:09.296) |
| failed requests in the 30 s renewal window | 1 of 1200 | 2 of 1200 (11:03:09.245 m1 and 11:03:09.246 m2, 0.07 s after the add answer, empty reply) |
| failed requests in the 30 s control window | 3 of 1200 | 3 of 1200 (11:03:43.246 m2, 11:03:44.295 m1, 11:03:44.296 m2, empty reply) |
| failed requests, whole run | 4 of 3401 | 5 of 3402 |
| largest latency | 146 ms | 267 ms |

All 5 failures are an empty reply (harness error `IndexError` on parsing the status line). No request got a wrong status. Requests per second were 39 to 41 in every second of both windows (40 in all but a few). Renewal-window failures (2) <= control-window failures (3): pass.

All 15 observations in order:

| # | Observation | Expected | Observed | Verdict |
|---|---|---|---|---|
| 1 | renewal of Q under load: nca cert add later-renewed | answer with id bcd64a7eb966 (covers ['app.vcert.test', 'q-only.vcert.test']) | rc 0, id bcd64a7eb966, replaced ['3be4ff2d711f'], routes ['app.vcert.test/'] | pass |
| 2 | load: duration and rate | a load of at least 60 s at 20 requests per second through each ingress machine | 85.1 s; requests per ingress {'m1': 1701, 'm2': 1701}; 40.0 per second in all | pass |
| 3 | renewal: each ingress returns the new leaf within 10 s | each ingress machine first returns the new leaf at most 10 s after the add answer | m1: +0.17 s after the add answer; m2: +0.17 s after the add answer | pass |
| 4 | renewal: replaced and list | replaced lists 3be4ff2d711f; nca cert list no longer holds it | replaced ['3be4ff2d711f']; list ['6bdd9daf8dc4', '7de87eacd57f', 'bcd64a7eb966', 'd33a4ee72b39'] | pass |
| 5 | renewal vs control: failed requests in the 30 s windows | failed requests in the 30 s around the renewal <= those in the 30 s around the control | renewal window 2 of 1200; control window 3 of 1200; control deploy rc 0 | pass |
| 6 | add a covering wildcard (different name set): nca cert add wildcard-two | answer with id ba9de348bb19 (covers ['*.vcert.test']) | rc 0, id ba9de348bb19, replaced [], routes [] | pass |
| 7 | specific certificate survives a covering wildcard | specific certificate d33a4ee72b39 still stored and served for exact.vcert.test | listed True; replaced []; served ['d33a4ee72b39', 'd33a4ee72b39'] | pass |
| 8 | identical re-add | 200, the same ID, no new event | status 200, id ba9de348bb19, new events [] | pass |
| 9 | identical re-add through the CLI | id ba9de348bb19 | rc 0, id ba9de348bb19 | info |
| 10 | add the unrelated specific certificate: nca cert add unrelated | answer with id 82c0d0fefde8 (covers ['uncovered.other.test']) | rc 0, id 82c0d0fefde8, replaced [], routes ['uncovered.other.test/'] | pass |
| 11 | removal of the only covering certificate is refused | 409 conflict with details.routes ['uncovered.other.test/'] | 409 conflict details.routes ['uncovered.other.test/'] | pass |
| 12 | refused removal leaves the certificate served | the certificate is still stored and served by both ingress machines | served ['82c0d0fefde8', '82c0d0fefde8']; stored True | pass |
| 13 | refused removal through the CLI | a nonzero exit naming the conflict | rc 1, {"error":{"code":"conflict","message":"certificate 82c0d0fefde8 is the only stored certificate for routes uncovered.other.test/; they would fall back to ACME: r | info |
| 14 | forced removal | 200 {"removed": true} | 200 {'removed': True} | pass |
| 15 | second removal | 200 {"removed": false} | 200 {'removed': False} | pass |

## What changed against the first run

Nothing in the verdicts: 13 pass and the same 2 informational rows (identical re-add through the CLI: rc 0, same id; refused removal through the CLI: rc 1, error code `conflict`). Numbers differ within noise: the renewal window had 2 failed requests instead of 1, the control window 3 as before, the largest latency was 267 ms instead of 146 ms (the host was loaded, load 12 to 13). The renewal is still served on both ingress machines within 0.2 s.
