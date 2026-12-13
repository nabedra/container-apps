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
| VCERT-004 | Key confidentiality and access | invariant | PASS | [Evidence](evidence/certificates/VCERT-004.md). One attempt: the test now obtains a real responder attempt credential, which gets `403` on all four routes (PR #89). The custom role clause of the record was corrected (PR #87). |
| VCERT-005 | Expiry and recovery | liveness | PASS | [Evidence](evidence/certificates/VCERT-005.md). One attempt, to close a gap in what was observed: the expiry test is now driven by the leader's own due list (PRs #84 and #85). Not run: a real election and the task's timer. |

Verdicts set on 2026-12-13. Live runs used the binary from `eae440ee`; the six fixed tests last ran on the release head with PR #89. Later merges changed tests, documents and one method that exposes the expiry due list (PR #84), not behaviour. The rubric file changed once since the freeze, in VCERT-004; the old and new text are below.

## Release gates

| Gate | State |
|---|---|
| `cargo fmt --all -- --check` | Passes, locally and in CI. |
| Fixed tests, `daemon/tests/v3_certificates.rs` | All six pass in one run on the release head with PR #89 (`6 passed; 0 failed`). |
| Fixed Python tests, `sdk/python/tests/test_certificates.py` | 26 of 26 pass. |
| Named live check, VCERT-002 then VCERT-003 on three Docker machines | Passes on the retest, with no failed observation. |
| Full `cargo test --locked` | Not green, and not because of 1.2.1. The shared test helper `Cluster::wait_serving` still polls `/v2/local/status`, which the 1.2.0 base retired, so every older test that starts a cluster through it times out. The certificate tests use a new v3 helper, `tests/support/v3.rs`. The CI run on `release/1.2.1` had not finished when this was written. |
| Older Python tests | `test_surface.py`, `test_package.py`, `test_gap_a.py` and `test_readme.py` already failed on the 1.2.0 base and still do. |

## Rubric change after the freeze

One change, on 2026-12-13, in VCERT-004. The record contradicted the product, not the other way round: custom roles were removed in 1.1.0 (`daemon/src/api/v2/scope.rs`: "custom roles were removed in nca 1.1.0"), the README lists them under "Not supported", a release build has no route that creates one, and the 1.2.0 authorization oracle does not name them. The 1.2.1 plan took the clause from the older role model. Of the two ways to resolve it, keeping `/v3` closed to custom roles is the safer one, so the record was corrected and the product was not.

| Column | Old text | New text |
|---|---|---|
| specification | List and get accept read keys and the custom role `certificates.read`. | List and get accept read keys. A custom-role token is refused on all four routes, as on every `/v3` route since 1.1.0. |
| pass_criteria | Call the four routes with an admin key, a read key, a `certificates.read` role key, a deploy key, an infrastructure key, a responder attempt credential and a join token, and compare each status with the access table. | Call the four routes with an admin key, a read key, a custom-role token granted `certificates.read`, a deploy key, an infrastructure key, a responder attempt credential and a join token, and compare each status with the access table. The custom-role token is refused on all four. |

Freeze hash before: `9aa6007a52a0316b4308947ac1ac856bc7c9572fe6a137bf6c15eb0184f08542`. After: `c9f3148dd41a8b0800ffa147644d2a2cfbd3dd487235ced53150f6ec2e33a9d1`. No other cell changed.

## Plan statements settled at the freeze

The plan disagreed with itself in four places. The rubric and the product follow the right-hand column.

| Plan text | Settled as |
|---|---|
| The wire answers `{"removed": false}` for an unknown ID, while the `DeleteCertificate` apply row says `not_found`. | The wire wins. The handler turns the state machine's `not_found` into `200 {"removed": false}`, which keeps removal repeatable. |
| The serving record observes "exact beats wildcard and later expiry wins" after "one `nca cert add`". | One certificate cannot show precedence. The record adds one certificate per step. |
| `days_left` on `certificate.expiring` is not defined. | The remaining time in whole days, rounded up, when the event is emitted: 30, 14, 7 or 1 on a certificate that ages normally. |
| The five expiry events must be observed live, while the leader task runs hourly and an expired certificate cannot be added. | The five events are observed with a controlled clock in the fixed test `expiry_events`. The live check observes that a certificate keeps being served after it expires. |
