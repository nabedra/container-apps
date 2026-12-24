# VCERT-004 The private key is write-only and only authorized principals reach certificates

**PARTIAL_PASS**, 2026-12-24, second attempt. The sentence not observed: a custom-role token granted `certificates.read` is refused on all four routes. No such token can be made: the live cluster answers 400 to the request for one. Everything else was observed.

- Commit: 1.2.6 at `71880554a`. Run from `f91ab598f` of `check/older-a`, which adds only checks: `daemon/src`, `daemon/Cargo.*` and `sdk/python/src` are identical.
- Machine: one m7i.xlarge (4 CPU, 16 GB) AWS test machine (Ubuntu, kernel 7.0), the cluster of three in Docker containers on it: m1 and m2 take traffic, m3 does not.

Reading used (READINGS): the key may be in the clear only in the ingress's own state directory, 0600 in a 0700 directory; that directory, the units' journal, the table and the control socket are searched too.

| # | Sentence | Result |
|---|---|---|
| 1 | A certificate with a known key is uploaded from a password-protected PFX and a route it covers is served | PASS. m1 and m2 return its leaf |
| 2 | The key (base64, DER, scalar) and the passwords are in none of: admin API answers, events, daemon logs, the table (once `:2019/config` and the autosave file), views, `state.db`, `local.db`, backup, control socket | PASS. Hits only in the two files of sentence 3 (32 answers, 10 logs, a 1 MB backup, the views of m2 and m3 searched; the fixed test searches the view of both its nodes) |
| 3 | The key is found only in the ingress's state directory, `certificates/<hash of id>.json`, on m1 and m2, 0600 inside 0700; nothing on m3 | PASS |
| 4 | Access: admin, read, deploy, infrastructure, join token on list, get, add, remove | PASS live. Admin allowed; read allowed to list and get only; the other three 403 on all four |
| 5 | A responder attempt credential gets 403 on all four | PASS in the fixed test `authorization_and_secrecy` only, as in 1.2.1: none can be made on a running cluster from outside |
| 6 | A custom-role token granted `certificates.read` is refused on all four | **NOT OBSERVED.** `POST /v3/tokens` with that scope answers 400 (live), and the fixed test sees the same for another custom name. In 1.2.1 a test-only legacy route made such a token; that route no longer exists |
| 7 | Peer key route: 403 and no key for a non-ingress machine, an unselected ID, and a selected plus an unselected ID | PASS live |
| 8 | Control: the ingress machine's request for its selected ID returns the key, and the search finds planted copies | PASS. 200 with the uploaded key; all 6 needles found in planted files |

Fixed test `authorization_and_secrecy` 1 passed; SDK `test_certificates.py` 26 passed. The script's own observations: none failed, and its exit was 0. The verdict is PARTIAL_PASS because of sentence 6.

## Remark, not a sentence of the row

With a `nca` that only root may run (mode 0700), `nca setup` on a fresh machine exits 0 and the ingress runs: the unit is up, its program is a copy at `/usr/local/libexec/nca/nca` with mode 0755, and port 80 answers (404, no route). Two testers saw this broken on an older commit.

## Attempts: 2 of 2

**Attempt 1** (from `2d47cf46f`) failed because of the check, not the product: the search control called a method of the known key, which is a dictionary, so the search and the peer route (sentences 2, 3, 7, 8) were not observed; a list comparison of the VCERT-001 part also failed. The repair, its diff and the offline replay are in [VCERT-001](VCERT-001.md#attempts-2-of-2) (`assets/VCERT-001/repair.diff`).

## Run it again

`scripts/aws/check run VCERT-004 --ref check/older-a` (the script is `docs/testing/1.2.6/daemon/helpers/VCERT-004/aws.sh`; after the merge, name the branch that holds it).

Raw: `assets/VCERT-004/` (both attempts' observations, attempt 1's errors, `search.json` with every place searched, the printed lines).
