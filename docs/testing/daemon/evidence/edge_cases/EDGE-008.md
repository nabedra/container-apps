# EDGE-008 Out-of-range pagination parameters handled

[Rubric](../../rubrics/edge_cases.csv)

## Code and performance review

- Verdict: UNVERIFIED
- Source: [`page_request` in http.rs](../../../../../daemon/src/api/http.rs#L238), [`page` in db.rs](../../../../../daemon/src/state/db.rs#L631), [db.rs](../../../../../daemon/src/state/db.rs), [`events` in admin.rs](../../../../../daemon/src/api/admin.rs#L2761).
- Verification: The scoped run at 6831e4b passed with 150 apps and 2,100 events, continuation through voters, learners and a relaying member, and rejections across incorrect lists, clusters, filters and restore epochs. The scope-free signer control accepted a cross-scope token and the regression caught it. Tags bind the cluster or daemon identity, restore epoch, canonical route and normalized filters. [Hosted API and scope control](https://github.com/nabedra/container-apps/actions/runs/47729432029/job/146335175510) [Passing model and witnesses](https://github.com/nabedra/container-apps/actions/runs/47726298889/job/146325348429)
- Performance: The scoped fixture checks 2,100 events and a 1,000-item event page. No latency or memory measurement was collected.
- Outstanding: Complete the exact per-route limit and filter matrix, and verify the supported mixed-binary boundary. The guarantee applies to patched endpoints. Older directly serving binaries retain legacy pagination behavior.

## December 7 laptop replay

The fixture uses the locally staged code and its real test entry point. [Source and command](../shared/assets/laptop-scale/provenance.txt)

The simulated cross-voter fixture checked continuation provenance, route scope, and invalid or tampered tokens. The stage took 13.18 s with a 180 s timeout. [Fixture log](../shared/assets/laptop-scale/pagination.log)
