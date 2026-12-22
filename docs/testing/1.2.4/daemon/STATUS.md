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
| VSTART-001 | A pod is ready within 1 second when the image is on the machine | use-case | FAIL | 95% of pods were ready within 1.055 s against the bound of 1.000 s, on `12af2d56` with the laptop quiet (half within 0.676 s; 1.2.3 in the same check: 2.975 s). Both attempts are used: the fix round's build measured 1.180 s and is not merged. [Evidence](evidence/start/VSTART-001.md), [readings](../README.md) |
| VUPD-001 | An update started by hand moves every machine while apps and deploys keep working | use-case | PASS | Every sentence observed on `12af2d56`, the control included: all 5 machines on the new version after 129 s, 6,407 requests and 32 deploys without a failure. One attempt used. [Evidence](evidence/self_update/VUPD-001.md) |
| VUPD-002 | A cluster finds and installs a new release by itself within a day | liveness | PASS | Every sentence observed on `12af2d56`, the control included. The check interval was 60 s in part 2, as the record asks; a real day was not waited. [Evidence](evidence/self_update/VUPD-002.md) |
| VUPD-003 | A machine never runs a release it could not verify | invariant | PASS | Every sentence observed on `12af2d56`, the control included: nine releases refused, each with its reason. [Evidence](evidence/self_update/VUPD-003.md), [reading](../README.md) |
| VUPD-004 | A machine whose new version does not start goes back to the old one | use-case | PASS | Every sentence observed on `12af2d56`, the control included, under two readings. [Evidence](evidence/self_update/VUPD-004.md), [readings](../README.md) |
| VUPD-005 | A daemon killed in the middle of an update comes back whole | invariant | PASS | Every sentence observed on `573ac3c5`, the control included. The first check lost one request of 1,728 when a machine was killed; the ingress was fixed (PR #580) and the second check lost none. Both attempts used. [Evidence](evidence/self_update/VUPD-005.md) |
| VNET-004 | Machines reach each other on a host that confines the `wg` program | use-case | PASS | Sentences (1), (3), (4) and (5) observed on `release/1.2.5` at `3f963154`, on GitHub's Ubuntu 26.04 runners with the profile in force; the control (the build before the fix) failed (1): 0 of 6 pairs of machines answered. Sentence (2) is left out by its own text until NCA no longer uses the `wg` program. In (4) the handshakes stayed the same; none moved forward in the 45 s between the readings. [Evidence](evidence/network/VNET-004.md) |
