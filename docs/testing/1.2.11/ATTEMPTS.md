# Local scaling checks

VSC-001, VSC-002 and PYSC-001 passed on their first runs.

## VPOD-004 autoscaling

The first invocation at `32231e557` stopped after 60 seconds waiting for three voters
and a `worker_receipts` flag. Commit `6cf60e535` removed the activation flag.
The daemon now handles these receipts unconditionally. No scaling assertions ran.

Before the fixture correction, VPOD-004 autoscaling has one attempt left. Replace the
obsolete startup prerequisite with current cluster readiness and rerun that case only.
This round touches no product code and no other record.

The [second invocation](daemon/evidence/scaling/VPOD-004-autoscaling.md) at `321e393df`
passed all 20 autoscaling scenarios after the fixture correction. No attempts remain.
