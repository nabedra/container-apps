# EDGE-008 Out-of-range pagination parameters handled

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: FAIL
- Source: [`page_request` in http.rs](../../../../../daemon/src/api/http.rs#L238), [`page` in db.rs](../../../../../daemon/src/state/db.rs#L631), [db.rs](../../../../../daemon/src/state/db.rs), [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761).
- Verification: Round one rejects zero/nondecimal limits and clamps positive values above the cap. The remaining cross-route and cross-cluster token criteria are violated by existing tokens that encode a raw key or event cursor without any origin binding. The paired hosted check compares numeric boundaries on three voters with the original handlers. [review_admin_boundaries.rs](../../../../../daemon/tests/review_admin_boundaries.rs). [Hosted boundary repair run](https://github.com/nabedra/container-apps/actions/runs/47718284815).
- Performance: The exact 2,100-event fixture and 1,000-item event page have not been measured in this check.
- Outstanding: Demonstrate the five specified route cases, invalid and truncated tokens, different filters, and cross-cluster rejection. Bind continuations to origin while preserving pagination compatibility.
