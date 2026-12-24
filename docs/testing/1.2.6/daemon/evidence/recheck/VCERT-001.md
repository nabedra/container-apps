# VCERT-001 Every accepted file form stores one certificate and every refusal stores nothing

**PASS**, 2026-12-24, second attempt.

- Commit: 1.2.6 at `71880554a`. Run from `f91ab598f` of `check/older-a`, which adds only checks: `daemon/src`, `daemon/Cargo.*` and `sdk/python/src` are identical.
- Machine: one m7i.xlarge (4 CPU, 16 GB) AWS test machine (Ubuntu, kernel 7.0), the cluster of three in Docker containers on it.

| # | Sentence | Result |
|---|---|---|
| 1 | The five accepted forms of one key pair give the same `id`, `domains`, `issuer`, `key_type` and dates; PKCS#8, PKCS#1, SEC1 and encrypted PKCS#8 keys; a private chain with its self-signed root | PASS. Fixed test `v3_certificates accepts_every_format` |
| 2 | The stored chain holds no self-signed certificate | PASS. Same test |
| 3 | One input for each row of the checks table: kind, message and path as in the table; the set unchanged after each refusal | PASS. Fixed test `rejects_bad_input` |
| 4 | Control: a valid upload after each refusal succeeds | PASS. Same test (2 passed of 2) |
| 5 | Live add: Python, `nca cert --json` and HTTP give equal objects | PASS. 8 fields equal; the id is the first 12 hex of the leaf's SHA-256 |
| 6 | Live list: equal | PASS. Same certificate, same two ids, every HTTP item has one. The one domain without a certificate yet (`app.vcert.test`, `automatic`) is the same in all three |
| 7 | Live get and remove: equal | PASS. Equal objects; removed through Python, then `{"removed": true}` and `{"removed": false}` through the CLI and HTTP |
| 8 | Error kind and path equal for a missing password, a wrong password and a removal conflict | PASS. `invalid` at `password` twice; `conflict` with no path, HTTP and CLI naming the route |

SDK `test_certificates.py`: 26 passed. 1.2.6 lists a domain without a certificate as an entry without an `id`: in the SDK's and the CLI's list itself, and in `pending` beside `items` over HTTP (`docs/api/v3.md`).

## Attempts: 2 of 2

**Attempt 1** (from `2d47cf46f`) failed because of the check, not the product:

- The list comparison sorted the ids of all entries, and the entry without one made Python raise `TypeError`. So sentence 6 was not observed.
- Later in the same script (VCERT-004's part) the search control called a method of the known key, which is a dictionary (`AttributeError`).

All other sentences of this record passed in attempt 1.

**The repair** (`f91ab598f`, `assets/VCERT-001/repair.diff`): ids are compared for the entries that have one, and the entries without one by domains, kind and routes across the three, which is one observation more than before. The search control takes the key's text from the dictionary. Two more places of the same kind were repaired before they were reached: a late CLI list reads an id that may be missing, and the peer route's "key in the body" now also sees a key inside a JSON string. No rule got softer.

Before attempt 2 the repaired lines ran against what attempt 1 had recorded (`assets/VCERT-001/replay.py.txt`, `replay.txt`): the old lines raise the same two errors, the repaired ones pass, and three made-up differences fail. Attempt 1 had recorded the HTTP `items` whole and the first entry of the CLI's list, but no SDK answer and no `pending` entry (its log cut the answers), so that entry was made from the daemon's type. Attempt 2 saw the real one and records the three answers whole (`list-answers.json`).

## Run it again

`scripts/aws/check run VCERT-001 --ref check/older-a` (the script is `docs/testing/1.2.6/daemon/helpers/VCERT-001/aws.sh`; after the merge, name the branch that holds it).

Raw: `assets/VCERT-001/` (both attempts' observations, attempt 1's errors, the three list answers).
