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
| VCERT-001 | Upload and client agreement | use-case | PENDING | Not run yet. |
| VCERT-002 | Serving | invariant | PENDING | Not run yet. |
| VCERT-003 | Renewal and removal | liveness | PENDING | Not run yet. |
| VCERT-004 | Key confidentiality and access | invariant | PENDING | Not run yet. |
| VCERT-005 | Expiry and recovery | liveness | PENDING | Not run yet. |

## Plan statements settled at the freeze

The plan disagreed with itself in four places. The rubric and the product follow the right-hand column.

| Plan text | Settled as |
|---|---|
| The wire answers `{"removed": false}` for an unknown ID, while the `DeleteCertificate` apply row says `not_found`. | The wire wins. The handler turns the state machine's `not_found` into `200 {"removed": false}`, which keeps removal repeatable. |
| The serving record observes "exact beats wildcard and later expiry wins" after "one `nca cert add`". | One certificate cannot show precedence. The record adds one certificate per step. |
| `days_left` on `certificate.expiring` is not defined. | The remaining time in whole days, rounded up, when the event is emitted: 30, 14, 7 or 1 on a certificate that ages normally. |
| The five expiry events must be observed live, while the leader task runs hourly and an expired certificate cannot be added. | The five events are observed with a controlled clock in the fixed test `expiry_events`. The live check observes that a certificate keeps being served after it expires. |
