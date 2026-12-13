# 1.2.1 certificates review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `release/1.2.0` at `2e95890` |
| Branch | `release/1.2.1` |
| Plan | [plans/1.2.1](../../../../plans/1.2.1/README.md) |
| Rubric frozen | 2026-12-13, before any product code |

The 1.2.0 records stay frozen under `docs/testing/1.2.0` and their verdicts are not carried.

## Records

Five records in [certificates.csv](rubrics/certificates.csv). The plan listed seven. The user capped the set at five on 2026-12-13, so two were merged with no observation dropped: the plan's PYV-007 (client agreement) is the last part of VCERT-001, and the plan's VCERT-006 (recovery) is the last part of VCERT-005.

Each record gets at most two fix attempts. After the second failed attempt the record is reported as not passing, with the facts.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VCERT-001 | Upload and client agreement | use-case | PASS | [Evidence](evidence/certificates/VCERT-001.md). One fix attempt: the CLI now reports the daemon's missing-password error (PR #79). |
| VCERT-002 | Serving | invariant | PASS | [Evidence](evidence/certificates/VCERT-002.md). One fix attempt: an internal route was served the stored wildcard leaf (PR #80). The retest passed all 65 observations. |
| VCERT-003 | Renewal and removal | liveness | PASS | [Evidence](evidence/certificates/VCERT-003.md). No fix needed. The renewed leaf was served 0.17 s after the add answer. |
| VCERT-004 | Key confidentiality and access | invariant | PARTIAL_PASS | [Evidence](evidence/certificates/VCERT-004.md). Every observation made passed. Not observed: a custom role, which `/v3` refuses, and a responder attempt credential. |
| VCERT-005 | Expiry and recovery | liveness | PASS | [Evidence](evidence/certificates/VCERT-005.md). One attempt, to close a gap in what was observed: the expiry test is now driven by the leader's own due list (PRs #84 and #85). Not run: a real election and the task's timer. |

Verdicts set on 2026-12-13. Live runs used the binary from `eae440ee`; the six fixed tests ran on `87fdce94`, which adds only PRs #84 and #85. The rubric file is unchanged since the freeze.

## Release gates

| Gate | State |
|---|---|
| `cargo fmt --all -- --check` | Passes, locally and in CI. |
| Fixed tests, `daemon/tests/v3_certificates.rs` | All six pass in one run on `87fdce94` (`6 passed; 0 failed`). |
| Fixed Python tests, `sdk/python/tests/test_certificates.py` | 26 of 26 pass. |
| Named live check, VCERT-002 then VCERT-003 on three Docker machines | Passes on the retest, with no failed observation. |
| Full `cargo test --locked` | Not green, and not because of 1.2.1. The shared test helper `Cluster::wait_serving` still polls `/v2/local/status`, which the 1.2.0 base retired, so every older test that starts a cluster through it times out. The certificate tests use a new v3 helper, `tests/support/v3.rs`. The CI run on `release/1.2.1` had not finished when this was written. |
| Older Python tests | `test_surface.py`, `test_package.py`, `test_gap_a.py` and `test_readme.py` already failed on the 1.2.0 base and still do. |

## Plan statements settled at the freeze

The plan disagreed with itself in four places. The rubric and the product follow the right-hand column.

| Plan text | Settled as |
|---|---|
| The wire answers `{"removed": false}` for an unknown ID, while the `DeleteCertificate` apply row says `not_found`. | The wire wins. The handler turns the state machine's `not_found` into `200 {"removed": false}`, which keeps removal repeatable. |
| The serving record observes "exact beats wildcard and later expiry wins" after "one `nca cert add`". | One certificate cannot show precedence. The record adds one certificate per step. |
| `days_left` on `certificate.expiring` is not defined. | The remaining time in whole days, rounded up, when the event is emitted: 30, 14, 7 or 1 on a certificate that ages normally. |
| The five expiry events must be observed live, while the leader task runs hourly and an expired certificate cannot be added. | The five events are observed with a controlled clock in the fixed test `expiry_events`. The live check observes that a certificate keeps being served after it expires. |
