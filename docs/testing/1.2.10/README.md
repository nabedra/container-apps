# 1.2.10 automatic controllers and private app wake

I add machines without picking roles and NCA chooses which ones keep the cluster running.

This extends the [self-hosted growth journey](../../product/USE_CASES.md#self-hosted-operator).
The [plan](../../../plans/automatic-controllers.md) shows “join --peer” and the owner approved
“invitation.txt” containing the address. A new invitation works alone. Keep the explicit peer for
old grants and scripts. Preserve peer authentication in either case.

## Controller results

All nine automatic-controller records passed under the documented
[zone requirement](#reading-the-zone-requirement). The original local run covered
eight records in full. The [AWS follow-up](daemon/evidence/controllers/VCTL-006.md)
showed that the same worker waited with two zones serving at min 2 and max 3,
then became a controller only after all three zones served at min 3 and max 4.
All 138 requests succeeded and all six deployments became ready. Configuring
only two zones remains unsupported.

- [Growth and shrink](daemon/evidence/controllers/VCTL-003.md) preserved the running
  app and its volume. [Replacement](daemon/evidence/controllers/VCTL-004.md) needed
  a healthy majority and five minutes of continuous loss after the leadership change.
- [The upgrade from 1.2.9](daemon/evidence/controllers/VCTL-005.md) preserved all four
  roles, served all 68 requests and completed seven deployments. The old fixture
  used a shortened update interval and local signing trust.
- [The scale check](daemon/evidence/controllers/VCTL-008.md) committed 24 of 24
  deployments, with the same three voters at 3 and 30 emulated workers.
- [The installer check](daemon/evidence/controllers/VCTL-007.md) requested exactly
  two missing placements for 500 simulated workers with the approved budget.
  An additional claim on that synthetic database returned `unavailable`. Its cause
  remains open. Issuance on a clean host and both rejection controls succeeded.

See the [attempt log](ATTEMPTS.md) for targeted fixture corrections. Several WSL
wrappers returned errors after the checks completed. The individual records describe
the recorded assertions, cleanup and wrapper diagnostics.

## Frozen coverage

[Daemon records](daemon/rubrics/controllers.csv) · [Python record](sdk/python/rubrics/controllers.csv) ·
[Daemon verdicts](daemon/STATUS.md) · [Python verdicts](sdk/python/STATUS.md)

| Record | Affected earlier guarantees checked here |
| --- | --- |
| VCTL-001 | VSET-001, COR-010, SEC-004, VRLT-011 · setup, join and trust |
| VCTL-002 | SEC-002–003, SEC-202–204, CON-001, VDEP-001/005/006 · enrollment and scope |
| VCTL-003 | COR-007/011, VRLT-001/002 · growth, voting and handover |
| VCTL-004 | VRLT-002/009, FT-022/028 · majority and recovery |
| VCTL-005 | VUPD-001–005, VRLT-012, REC-027/028 · update and restore |
| VCTL-006 | VMS-001/002, VRLT-003/007, REC-020, VVOL-001 · placement and safe removal |
| VCTL-007 | VAWS-001/002/004/005, VRLT-004/007/008/010, SEC-301/302 · handler and installer |
| VCTL-008 | COR-007, VRLT-002/003 · vote stability and placement at scale |
| PYCTL-001 | PYRLT-001, PYCOR-012/016/032, PYSEC-004/010 · Python invitations and compatibility |

Earlier freezes and verdicts stand. The final [1.2.9 results](../1.2.9/README.md)
landed after this freeze, including the live installer run. VCTL-007 checks the
changed 1.2.10 installer locally. It makes no claim about live AWS behavior in 1.2.10.

## Reading the zone requirement

VCTL-006 says “Set worker min 2 max 3 across two required zones.” The 1.2.9
[daemon contract](../../../daemon/src/contract/normalize.rs) requires “three or more
distinct AWS availability zones” when a zone list is supplied. The SDK has the same
minimum. Keep that placement guarantee and record rejection of a two-zone declaration.
Require both observed ingress zones to remain ready at each transition. Distinguish
coverage observed by the fixture from coverage enforced by cluster policy. Observing
two zones alone cannot prove enforcement.

The AWS follow-up keeps the three-zone policy active throughout. At min 2 and
max 3, two zones must serve traffic. An eligible third worker would leave two
workers after promotion, so the floor alone cannot explain a refusal. Require an
explicit placement denial while the third zone has no ingress. Then set min 3
and max 4, add ingress there and observe the same candidate. Both phases have one
worker above the floor when making the decision. Report which zones remained
ready and whether promotion waited for the third. Neither phase demonstrates
that a list of exactly two zones can be configured.

## Private sleep and wake

The [private app use case](../../product/USE_CASES.md#self-hosted-operator) adds
[VZERO-003](daemon/rubrics/sleep_and_wake.csv). Its evidence belongs in
`daemon/evidence/sleep_and_wake/VZERO-003.md`. This record covers the changed parts of
VZERO-001/002, PYV-008, earlier minimum validation and VNET-001/002 of 1.2.0.

VZERO-001 said “without a route and without an external total rule is `invalid`” and
“`connects_to` naming a request-woken app” was also invalid. PYV-008 expected the first error
across clients. Those rules prevented a private app from answering its first request.
From 1.2.10 a primary TCP port is sufficient, including when the app is deployed before its
callers. A portless app still needs another wake source. An allowed caller can use the service
name at zero, even though VNET-002 previously listed only ready replicas. Slot names still
identify ready pods. Knowing an address grants no access. This keeps the ordinary connection
and lets callers share one start without exposing a public route. The public route checks,
other grant restrictions and historical freezes stand.

## Check conditions

- The owner authorized one AWS follow-up for VCTL-006. Use the existing test stack
  and runner for the missing promotion check with three real zones, three ingress
  workers and room for one more worker. Keep the runner's budget, lifetime and
  cleanup checks. The original two-zone declaration remains unsupported.
- All other checks here stay local. Use separate Linux clones and Docker clusters
  in WSL Ubuntu, local delivery and signed update fixtures, simulated zones and
  provider APIs. Identify emulated components in evidence. Local timed runs wait
  for load below 8 and run one at a time.
- Where specified, the traffic rule means one GET per second to a healthy route and one deploy
  of another app every 10 seconds during changes, at least one of each. Require every GET to
  return 200 and each deploy to reach Ready within 90 seconds. Route through the surviving
  majority. Exclude only deliberate rejection probes and periods with no majority.
- Run each record once. Start with two attempts left per record. Log affected IDs and attempts
  remaining before fixes. Rerun only failed parts once. Use helpers under each component's
  `helpers/<ID>/` and evidence under `evidence/controllers/<ID>.md`.
- Run `python3 docs/testing/1.2.10/check.py` to validate the freeze and verdicts.
  Add `--release` to require every PASS.
