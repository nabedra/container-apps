# 1.2.0 public beta review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| 1.1 baseline | `9b8f5b2` |
| Branch | `release/1.2.0` |
| [Candidate inputs](../../CANDIDATE.md) | Local source manifest |
| Review opened | 2026-12-12 |
| Verdict | NOT ACCEPTED |

## Summary

| Guarantees | PASS | FAIL | PENDING | BLOCKED | PARTIAL_PASS |
|---:|---:|---:|---:|---:|---:|
| 6 | 4 | 0 | 0 | 0 | 2 |

## Functional coverage

| Group | Total | Pass | Fail | Pending | Blocked | Partial pass |
|---|---:|---:|---:|---:|---:|---:|
| Canonical declarations | 1 | 1 | 0 | 0 | 0 | 0 |
| Confidential diagnostics | 1 | 0 | 0 | 0 | 0 | 1 |
| Connection and trust | 1 | 0 | 0 | 0 | 0 | 1 |
| Deployment outcomes | 1 | 1 | 0 | 0 | 0 | 0 |
| Packaging and public API | 1 | 1 | 0 | 0 | 0 | 0 |
| Temporary app lifecycle | 1 | 1 | 0 | 0 | 0 | 0 |

## Rubric coverage

| Group | Total | Pass | Fail | Pending | Blocked | Partial pass |
|---|---:|---:|---:|---:|---:|---:|
| compatibility | 1 | 1 | 0 | 0 | 0 | 0 |
| correctness | 3 | 3 | 0 | 0 | 0 | 0 |
| security | 2 | 0 | 0 | 0 | 0 | 2 |

## Guarantee status

| ID | Functionality | Name | Status | Evidence or next check |
|---|---|---|---|---|
| PYV-001 | Packaging and public API | Release artifacts expose the v3 Python contract | PASS | [Evidence](evidence/compatibility/PYV-001.md) |
| PYV-002 | Connection and trust | The SDK connects only to the authenticated v3 cluster | PARTIAL_PASS | [Evidence](evidence/security/PYV-002.md) |
| PYV-003 | Confidential diagnostics | SDK output redacts credentials and secret file contents | PARTIAL_PASS | [Evidence](evidence/security/PYV-003.md) |
| PYV-004 | Canonical declarations | Python and v3 admission agree on declarations | PASS | [Evidence](evidence/correctness/PYV-004.md) |
| PYV-005 | Deployment outcomes | The SDK reports the committed generation and typed outcomes | PASS | [Evidence](evidence/correctness/PYV-005.md) |
| PYV-006 | Temporary app lifecycle | The SDK controls and reports one runtime deadline per activation | PASS | [Evidence](evidence/correctness/PYV-006.md) |
