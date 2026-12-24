# VCERT-002 Each HTTPS route is served with the stored certificate selected for its domain

**PASS**, 2026-12-24.

- Commit: 1.2.6 at `71880554a`. Run from `2d47cf46f` of `check/older-a`, which adds only checks: `daemon/src`, `daemon/Cargo.*` and `sdk/python/src` are identical.
- Machine: one m7i.xlarge (4 CPU, 16 GB) AWS test machine (Ubuntu, kernel 7.0), the cluster in Docker containers on it.

Three machines: m1 and m2 take traffic (m2 is a worker), m3 does not. Six routes: exact, wildcard-covered, two labels under the wildcard, uncovered, `"internal"`, `https=False`.

## What the check observes of 1.2.6's own ingress

Real TLS handshakes to m1 and m2 with each name as SNI, and plain HTTP, after each add.

| # | Sentence | Result |
|---|---|---|
| 1 | After adding the wildcard, the covered names get the stored leaf, on both ingress machines | PASS. exact and app get the wildcard's leaf on m1 and m2 |
| 2 | The two-label, uncovered and internal names never get a stored leaf | PASS. Two-label and uncovered: the handshake is refused (no certificate can be got in the test). Internal gets its own certificate |
| 3 | The `https=False` route is plain HTTP as before | PASS. 200 |
| 4 | An exact-name certificate that expires earlier than the wildcard takes the exact name | PASS |
| 5 | Of two certificates that both list one name, the later `expires_at` is served | PASS. Also when the earlier one is added after |
| 6 | Pod IDs and restart counts are equal before and after every add, and no deploy ran | PASS. Identical; the only event of each add is `certificate.added` |
| 7 | `routes` in `nca cert list` equals the handshakes | PASS after each of the four adds |
| 8 | Control: the checker reports a wrong expected fingerprint | PASS. Right fingerprint: no mismatch; wrong: 2 mismatches |

66 observations, none failed.

## What the fixed tests cover

`v3_certificates selection_and_render` (1 passed) and the SDK's `test_certificates.py` (26 passed). The first one tests the selection rule, the wildcard rule, `routes` on reads, the certificate part of the view and the rendered **Caddy** configuration. 1.2.6 renders that configuration only to move a cluster over from 1.2.5, so this part of the test says nothing about what 1.2.6 serves. What 1.2.6 serves rests on the handshakes above.

Raw: `assets/VCERT-002/results.json.gz`, `assets/VCERT-002/lines.txt`.

## Attempts

1 of 2. One complete run, which passed the check.

## Run it again

`scripts/aws/check run VCERT-002 --ref check/older-a` (the script is `docs/testing/1.2.6/daemon/helpers/VCERT-002/aws.sh`; after the merge, name the branch that holds it).
