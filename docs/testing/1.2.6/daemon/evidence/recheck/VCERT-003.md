# VCERT-003 A renewal is served within ten seconds and removal protects dependent routes

**PASS**, 2026-12-24.

- Commit: 1.2.6 at `71880554a`. Run from `2d47cf46f` of `check/older-a`, which adds only checks: `daemon/src`, `daemon/Cargo.*` and `sdk/python/src` are identical.
- Machine: one m7i.2xlarge (8 CPU, 32 GB) AWS test machine (Ubuntu, kernel 7.0), the cluster in Docker containers on it.

Reading used (READINGS): "one proxy load of the same class as adding a route" is one table sent to the ingress.

| # | Sentence | Result |
|---|---|---|
| 1 | 20 requests a second through both ingress machines for at least 60 s | PASS. 85.1 s, 1,701 requests on each |
| 2 | After the renewed certificate is added, each ingress machine returns the new leaf within 10 s | PASS. 0.06 s on m1 and on m2 |
| 3 | The add answer lists the old ID in `replaced`, the list no longer holds it | PASS |
| 4 | Failed requests in the 30 s around the renewal do not exceed those around the control (an unrelated route added) | PASS. 0 of 1,200 and 0 of 1,200 |
| 5 | A certificate for one name survives adding a wildcard that covers it | PASS. Still listed and still served on both |
| 6 | Identical files again: 200, the same ID, no new event | PASS |
| 7 | Removing the only covering certificate: 409 `conflict`, `details.routes` names the routes, still served | PASS. `['uncovered.other.test/']` |
| 8 | With `force`: `{"removed": true}`; a second removal: `{"removed": false}` | PASS |

Fixed tests: `v3_certificates renewal_and_removal` (1 passed), SDK `test_certificates.py` (26 passed). The row names no control beyond sentence 4.

Raw: `assets/VCERT-003/results.json.gz`, `lines.txt`, `requests.log.gz`.

## Attempts

1 of 2. One complete run, which passed the check.

## Run it again

`scripts/aws/check run VCERT-003 --ref check/older-a` (the script is `docs/testing/1.2.6/daemon/helpers/VCERT-003/aws.sh`; after the merge, name the branch that holds it).
