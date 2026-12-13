# VRUN-004 designated responder authority

All stages ran once on candidate SHA-256 `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` (1.2.0 beta candidate, `nca-1.2.0`) on one fixture: three voting controllers m1, m2 and m4 and worker m3, each a Docker machine with its own inner Docker (prefix `nca-p104`, subnet `172.31.204`). The earlier evidence of this record came from other builds and was removed; nothing below is carried over from it.

## Registration and coverage (three controllers)

`candidate-coverage.jsonl`. Every rejection was posted to one controller and then compared on m1, m2 and m4 (declarations, identities, pause state, volumes, requests, runs, allocations, events): `changed_tables` is empty for every rejected case and no run was dispatched.

| Case | Result |
| --- | --- |
| storage declaration, no responder | 409 `external storage requires an active responder for volume.create` |
| observer-only batch | 409, same reason |
| responder missing one action | 409 `... for volume.delete` |
| `requires`, `connects_to`, non-actionable `on` on an infrastructure job | 400 each |
| two claims of the same action raced through m1 and m4 | one 200, one 409, all voters show only the winner, 0 dispatches |
| job `volume.*` against webhook `volume.attach` | 409 `both handle volume.attach` |
| same-batch responder, observer and persistent volume | committed (deployment d-5); responder and observer each ran for the create event |
| pause and removal of the sole responder: outstanding create, live attached volume, retained volume | 409 in all six cases, tables unchanged |
| coverage-preserving change (wildcard replaced by the same five explicit actions) | committed while the volume was live (d-6) |

Observer delivery was independent of the responder: both ran for the same event. A designated external webhook (`candidate-signed-responder.jsonl`) received signed create, detach and delete deliveries over HTTPS, verified by the receiver; completion was authenticated by a separately issued infrastructure key (principal `5ea2d39b6cfd`); no Authorization header was sent.

The first coverage run failed (`candidate-coverage-first-run-failed.*`): my helper answered detach and delete requests before the driver's run was dispatched, so the daemon correctly skipped those runs as obsolete. I added the dispatch wait and reran once, which passed.

## Phase-one authorization matrix

`candidate-roles-matrix.jsonl`: 221 requests, 0 deviations (45 each for read, deploy scoped to the ordinary job, user infrastructure key and responder-attempt key; 41 for admin, which ran last). Each deploy change was posted as preview and commit; each request is compared with the frozen oracle row, with state digests on m2 before and after.

- Deploy key: ordinary job image, command and literal env accepted (200, visible afterwards); secret env and secret file projection 403; every infrastructure job change (image, command, file, env, secret env, secret file, other secret, timeout, reservation) 403; a deploy key cannot list an infrastructure job in its allowlist at all (400 at creation). The `requires` and `connects_to` rows are 400 even for admin, so they carry no authorization signal.
- Read key, responder-attempt key and user infrastructure key: 403 on every write and preview; pause, resume, trigger, removal, controller invite, drain and removal of a controller, minting a key all 403 with state unchanged.
- User infrastructure key: worker invitation 201 and confirmation 200; unknown-worker drain 404; it answered an outstanding volume request (200, volume `failed`) after read, deploy and responder-attempt keys were each refused (403) on the same request.
- Admin: all changes accepted (secret and file projections included), duplicate claim 409, new infrastructure webhook on an already claimed action 409, pause and resume 200, controller invite 201.

`candidate-responder-routes.jsonl`: the whole v3 route table (83 routes plus 7 unrouted operations per family, 249 routes and 21 unrouted rows) run once for each of the capacity, volume and idle attempt keys against the "Responder attempt" row. Summary: 0 failures; per family 71 to 73 denied, 1 to 3 own-family writes reached the handler, 9 shared reads recorded, 7 unrouted operations. Real-target refusals (drain and removal of a controller, controller invite, drain and removal of the worker for non-idle families, answer to another request) were 403 with state unchanged (14 cases). The same 249 requests against the worker listener with the worker CA: 249 of 249 refused 403. Effective writes: the capacity attempt invited and confirmed a worker (201, 200), the storage attempt answered its own request (200, volume `failed`), the idle attempt drained (202) and removed its own worker m3. The idle family waited about 5 minutes for its event (machine idle timeout) because the standing idle attempt had been obsoleted by earlier work on m3; the first start of this script failed on a 5 s wait I had set too short (`candidate-responder-routes-first-run-failed.err`).

The roles matrix first run (`candidate-roles-matrix-first-run-failed.*`) failed on my helper: it applied the "no credential in response" assertion to admin responses that legitimately return a minted key, and expected 200 for a webhook claim that collides with the volume responder. Fixed, rerun once, passed.

## Metadata sentinel and pods

`candidate-pods-metadata.jsonl`. Each machine has a local sentinel (busybox httpd behind a veth, route to 169.254.169.254, body unique per machine). Fifteen pods: app, manual job, scheduled job and ordinary event pod on each of m1, m2, m4, plus infrastructure responders for capacity (m4), volume (m2) and idle (m1).

- Non-infrastructure pods: no credential-like name or value (env names only `NCA_SLOT`, `NCA_EVENT`, `NCA_ATTEMPT_TIMEOUT_MS`, `PATH` as applicable), no mounts, no daemon paths; `wget` and `nc` probes failed (`No route to host`, rc 1) in 1.1 to 1.33 s each, no sentinel body.
- Infrastructure pods: `NCA_API_KEY`, `NCA_ENDPOINT`, `NCA_EVENT`, `NCA_ATTEMPT_TIMEOUT_MS` present; HTTP and TCP probes received their own machine's sentinel body in 0.2 to 0.3 s. The sentinel logs show exactly 2 requests on each of m1, m2, m4 and 0 on m3, all from the infrastructure pods. The daemon rule on each machine: `ip daddr 169.254.169.254 ip saddr != <infrastructure pod IP> reject with icmpx admin-prohibited`.
- First run failed on my helper (sentinel log-tag regexp, cleanup of jobs with live runs); fixed and rerun once (`candidate-pods-metadata-first-run-failed.*`).

## Attempt lifecycle

`candidate-attempts.jsonl`, `candidate-attempts-timelines.json`. One capacity responder job, one run (`hr-a335c5708d4584f9`), four attempts on m2 with four distinct keys (fingerprints 2647247f8362, f8c4235356f6, 7e451f3a28e5, e6b841d40328). During each attempt 18 allowed and forbidden actions had 0 deviations and left state unchanged; the real worker invitation and confirmation were 201 and 200. Every earlier key was 401 once the next attempt began and all four were 401 after the run. Probes: read and write per voter every 0.15 s, plus real invitations.

| Case | Observed end | First refusal of the old key | Accepted after first refusal |
| --- | --- | --- | --- |
| crash (SIGKILL, exit 137) | 12:43:52.813 | 12:43:53.234 by m1, +420.5 ms | 0 (1 real invite and 6 probes accepted inside the window, first 126 ms after end) |
| timeout kill (80 s) | container died 12:45:16.983 | 12:45:15.866, 1117.5 ms before | 0 |
| authority failover (leader m1 killed and held down 12:45:24.328) | old container died +4503.4 ms | 12:45:27.751 by m4, +3423.3 ms after the kill, +116.6 ms after m2 first saw the new leader (+3306.7 ms) | 0 |
| clean exit (attempt 4) | 12:45:40.227 | 12:45:41.163 by m2, +936 ms | 0 (3 real invites and 15 probes accepted inside the window) |

All four are within 5 s. Interpretation to confirm: "zero stale writes" is read here as zero writes accepted after the first refusal by any voter; writes accepted between the observed exit and that refusal (crash 1, clean exit 3, failover 0, timeout 0) are inside the allowed 5 s and are reported, not hidden. 86 invitation tokens minted by the probes were revoked at cleanup. m1 was restarted and quorum regained.

## Scanner and control

`candidate-scan.jsonl`. Needles: 6 real credentials (four attempt keys, a worker invitation, the role matrix keys) with their secret pieces, each as raw, base64, base64url and hex (60 needles). Surfaces: journal of all machines and the fixture log (1.8 MB), every non-2xx API answer (1.2 MB, gzipped as `candidate-api-errors.jsonl.gz`), 393 events, 193 webhook deliveries (signature verified, 0 unverified; `candidate-webhook-deliveries.jsonl.gz`), logs of 82 runs, and API reads of jobs, runs, tokens, apps, volumes, machines, secrets and webhooks. Result: 0 hits for the real credentials. A synthetic canary injected through a missing-app request, a `logger` line, an app name and an app's own output was found on all six surfaces, so the scanner can see each channel. The fourth attempt printed its own key to its log: the stored run log reads `LEAK-CONTROL [redacted API key]`, so the daemon redacted it, and it is found verbatim nowhere. The first scan run failed because I expected that key in the run log; the product redacts it (`candidate-scan-first-run-failed.*`), and the helper was corrected and rerun once. The three attempt keys and invitation of the responder-route run were checked inline against all 1096 responses it recorded, but were not kept for the final scan.

## Mutation controls

Scratch copies of the daemon, patches in `helpers/jobs/VRUN-004/mutant-*.patch` and `build-control.sh`, debug builds. `mutant_checks.py` on the candidate (`candidate-controls.jsonl`): 9 of 9 assertions pass. On the observer mutant (SHA-256 `b4c14ee867488b94ac41df4478348a5a60746f4f82342c3b837ffd786e05e8e0`, an observer counts as coverage) the observer-only batch returned 200 (expected 409, seven tables changed), narrowing the responder returned 200 and pausing the sole responder returned 200 (`mutant-observer-coverage.jsonl`). On the scope mutant (`0e392a66c33a86ce0ddc19eb19354238c2b3ded1889e17a391d9b686448f9dbd`, any attempt may invite a worker) a storage attempt's worker invite returned 201 (expected 403) (`mutant-attempt-scope.jsonl`); its idle-attempt assertion did not run (the helper skips it when no idle attempt key is available). The candidate was reinstalled and its SHA-256 confirmed afterwards. The first candidate baseline had one failed assertion that was my helper's mistake: removing the responder job was refused by the pending-run rule rather than the coverage rule, and the live run moved tables by itself (`candidate-controls-first-run-failed.*`); that case is now an observation, not an assertion.

## Status

`candidate-final-status-redacted.json`: cluster status, machines and jobs after the stages, with no credential values.

## Files

- Helpers in `../../helpers/jobs/VRUN-004/`: `coverage.py`, `signed-responder.py` with `run_signed_responder.py`, `pods_metadata.py`, `sentinel.sh`, `attempts.py`, `roles_matrix.py`, `responder_routes.py`, `webhook_sink.py`, `scan.py`, `mutant_checks.py`, `build-control.sh`, `vrun4_lib.py`.
- Assets in `assets/VRUN-004/` (`candidate-*`, `mutant-*`); run order: coverage, signed responder, pods and metadata, attempts, controls on the candidate, roles matrix, mutants (replace binary, run, restore), responder routes, scan, cleanup.
