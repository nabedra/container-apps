# 1.2.6: new versions at once, and safer

| Metadata | Value |
|---|---|
| Plan | [plans/1.2.6/rollouts.md](../../../plans/1.2.6/rollouts.md) |
| Use cases | "If an update fails, the last healthy version keeps serving requests" and "I deploy with one call and wait until the app is ready", from [USE_CASES.md](../../product/USE_CASES.md) |
| Rubric frozen | 2026-12-24, before any product code. `sha256sum -c RUBRIC-FREEZE.sha256` in this folder |

Each record gets at most two attempts.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VROLL-001 | A new version answers as soon as it is ready | use-case | PENDING | Not checked yet. |
| VROLL-002 | A version that breaks on real requests never takes over | invariant | PENDING | Not checked yet. |

## Older records to check again on the commit that holds this

| Record | Why |
|---|---|
| PERF-019 | It failed because of the 10 s that this removes. Its second attempt |
| COR-081, COR-082, VNET-003 | Which pods get requests, and that a rollout loses none |
| VING-002 | Its part (2), rollouts under load |
| VUPD-001 | Deploys during an update, with machines on 1.2.5 and on 1.2.6 |

## Readings

None yet. A reading is written here before the counted run it concerns.
