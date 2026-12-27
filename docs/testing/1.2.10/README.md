# 1.2.10 automatic controllers and private app wake

I add machines without picking roles and NCA chooses which ones keep the cluster running.

This extends the [self-hosted growth journey](../../product/USE_CASES.md#self-hosted-operator).
The [plan](../../../plans/automatic-controllers.md) shows “join --peer” and the owner approved
“invitation.txt” containing the address. A new invitation works alone. Keep the explicit peer for
old grants and scripts. Preserve peer authentication in either case.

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

Earlier freezes and verdicts stand. These checks cover only affected behavior. In particular,
local simulation cannot close the live installer gap in VRLT-010.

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

## Local check conditions

- Owner scope for this version is local only. Use separate Linux clones and Docker clusters in
  WSL Ubuntu. Use local delivery and signed update fixtures, simulated zones and provider APIs.
  No AWS calls or remote runners. Identify emulated components in evidence. Timed runs wait for
  load below 8 and run one at a time.
- Where specified, the traffic rule means one GET per second to a healthy route and one deploy
  of another app every 10 seconds during changes, at least one of each. Require every GET to
  return 200 and each deploy to reach Ready within 90 seconds. Route through the surviving
  majority. Exclude only deliberate rejection probes and periods with no majority.
- Run each record once. Start with two attempts left per record. Log affected IDs and attempts
  remaining before fixes. Rerun only failed parts once. Use helpers under each component's
  `helpers/<ID>/` and evidence under `evidence/controllers/<ID>.md`.
- Run `python3 docs/testing/1.2.10/check.py` to validate the freeze and verdicts.
  Add `--release` to require every PASS.
