# 1.2.4 review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Baseline | `main` at `e7db1b6f` |
| Branch | `release/1.2.4` |
| Plan | [plans/1.2.4](../../../../plans/1.2.4/README.md) |
| Rubric frozen | 2026-12-21, before any product code. |

The older records stay frozen where they are. VSTART-001 is a stricter bound than PERF-011 and the cached pod start of VPERF-001, which keep their own verdicts.

## Records

Seven records: [start.csv](rubrics/start.csv), [self_update.csv](rubrics/self_update.csv) and [network.csv](rubrics/network.csv). VNET-004 was added on 2026-12-22, by the owner's decision, with [plans/wireguard-netlink.md](../../../../plans/wireguard-netlink.md), and frozen before its code.

Each record gets at most two attempts: a fix round that touches it, or a tester's rerun of its check, uses one. After the second it is reported as observed.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VSTART-001 | A pod is ready within 1 second when the image is on the machine | use-case | PENDING | No check has run. |
| VUPD-001 | An update started by hand moves every machine while apps and deploys keep working | use-case | PENDING | No check has run. |
| VUPD-002 | A cluster finds and installs a new release by itself within a day | liveness | PENDING | No check has run. |
| VUPD-003 | A machine never runs a release it could not verify | invariant | PENDING | No check has run. |
| VUPD-004 | A machine whose new version does not start goes back to the old one | use-case | PENDING | No check has run. |
| VUPD-005 | A daemon killed in the middle of an update comes back whole | invariant | PENDING | No check has run. |
| VNET-004 | Machines reach each other on a host that confines the `wg` program | use-case | PENDING | No check has run. |
