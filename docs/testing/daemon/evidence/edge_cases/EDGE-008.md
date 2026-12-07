# EDGE-008 Out-of-range pagination parameters handled

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`page_request` in http.rs](../../../../../daemon/src/api/http.rs#L238), [`page` in db.rs](../../../../../daemon/src/state/db.rs#L631), [db.rs](../../../../../daemon/src/state/db.rs), [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761).
- Verification: Patched endpoints reject empty, legacy, malformed, truncated and out-of-scope continuations. URL-safe HMAC-SHA256 tags bind the cluster or daemon identity, restore epoch, canonical route and normalized filters. The hosted test exercises 150 apps and 2,100 events, continued reads on voters, learners and a relaying member, and attempts with wrong lists, clusters, filters and restore epochs. [Hosted API and scope control](https://github.com/nabedra/container-apps/actions/runs/47729432029) [Passing model and witnesses](https://github.com/nabedra/container-apps/actions/runs/47726298889/job/146325348429)
- Performance: The exact 2,100-event fixture and 1,000-item event page have not been measured in this check.
- Outstanding: Confirm the hosted results, complete the exact per-route limit and filter matrix, and verify any supported mixed-binary cohort boundary. The current guarantee is limited to patched endpoints. Older directly serving binaries keep their legacy pagination behavior.
