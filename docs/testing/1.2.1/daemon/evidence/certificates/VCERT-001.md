# VCERT-001 Upload and client agreement

**Verdict: PASS**, after one fix attempt. Date: 2026-12-13. Product: `release/1.2.1` at `eae440ee`.

## What was observed

| Part of the pass criteria | Where | Result |
|---|---|---|
| The five accepted file forms give the same `id`, `domains`, `issuer`, `key_type` and dates, for an EC and an RSA-2048 key pair, with PKCS#8, PKCS#1, SEC1 and encrypted PKCS#8 keys | `daemon/tests/v3_certificates.rs`, test `accepts_every_format` | pass |
| A private chain with its self-signed root among the files is accepted, and the stored chain holds no self-signed certificate | same test | pass |
| One input per row of the checks table is refused with the error kind, message and path of the table, and the stored set is unchanged after each refusal | test `rejects_bad_input`, 12 inputs over HTTP on a one-node cluster | pass |
| Control: a valid upload after each refusal succeeds | same test | pass |
| Add, list, get and remove return equal objects through Python, `nca cert --json` and direct HTTP | [live note](VCERT-001-live.md), retest section | pass, all 8 fields equal |
| Equal error kind and path for a missing password, a wrong password and a removal conflict across the three clients | [live note](VCERT-001-live.md), retest section | pass after the fix |

## Fix attempt 1

The first live run found that `nca cert add --json` with an encrypted file and nothing on stdin reported its own error with no path ("no certificate password on stdin"), while Python and HTTP reported `invalid` at path `password`. PR #79 makes the CLI return the daemon's error unchanged. The live retest observed `invalid` at path `password` from all three.

## Limits

- The daemon receives no file names, so messages that the plan writes with `<file>` say `file <n>`, counted from 1.
- The live comparison of add answers used an identical re-add for the CLI and HTTP, after Python made the first add.
- These were only compiled or tried by hand by the implementer, not covered by a test: a PFX with an empty password, a leaf issued by a public root, and the limits of 8 files and 64 KiB.
