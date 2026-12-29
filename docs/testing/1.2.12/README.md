# 1.2.12 gradual rollouts

- I release a new version to a few visitors first, then to more, and go back at once if something breaks.
- I try a new version in production before any visitor sees it.

The plan is [gradual-rollouts.md](../../../plans/1.2.12/gradual-rollouts.md).

## What this version does to earlier records

An app that declares no steps keeps the 1.2.6 trial, so no earlier record changes its meaning. These are
touched by the code and get one new run each ([results](daemon/RECHECK.md)):

| Record | Why |
| --- | --- |
| [VROLL-001, VROLL-002](../1.2.6-rollouts/daemon/rubrics/) | The trial shares its code with the steps |
| [VSC-002](../1.2.11/daemon/rubrics/scaling.csv) | Scaling counts the pods of two versions |
| [VNET-003](../1.2.0/daemon/STATUS.md) | The last healthy version keeps serving after a failed update |
| FT-202 ([last run](../1.2.5/daemon/evidence/recheck/FT-202.md)) | A crash loop and a version that never gets ready still fail the rollout, and the old pods stay. Only these two of its cases are repeated |
| COR-081 ([last run](../1.2.6-rollouts/daemon/evidence/COR-081.md)) | The code that says which pods get requests changed |
| COR-082 ([last run](../1.2.6-rollouts/daemon/evidence/COR-082.md)) | How old pods leave and how the ingress shares the requests changed |

The repository suites run once on the final commit. They cover rollouts only in passing.
VUPD-001 is not repeated. VSTEP-010 covers the move from 1.2.11 with load.

One sentence of VROLL-002 gets a better product than it asks for: after a failed trial a lost pod of the
version before now comes back with its own variables (VSTEP-007).

## Where the checks run

All on the owner's laptop, without AWS and without a GitHub runner, as the owner asked for this version.
Attempts are in [ATTEMPTS.md](ATTEMPTS.md).
