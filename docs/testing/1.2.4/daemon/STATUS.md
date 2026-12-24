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

1.2.4 is not released by itself: 1.2.5 holds all of it. The verdicts below are those of 2026-12-23, on the commit that ships, `release/1.2.5` at `982a4fc9`, where every record was checked once more. What each record showed on 1.2.4 is in its evidence.

| Record | Name | Kind | Status | Note |
|---|---|---|---|---|
| VSTART-001 | A pod is ready within 1 second when the image is on the machine | use-case | PASS | On `release/1.2.5` at `982a4fc9`, on a quiet laptop, 95% of pods were ready within 0.308 s against the bound of 1.000 s, and half within 0.259 s; 1.2.3 in the same run: 2.821 s. Every other sentence held. On 1.2.4 itself the record failed with 1.055 s and used both attempts. These 210 samples were taken by the record's own script during the check of VFAST-001, so no attempt was added ([readings](../README.md)). [Evidence](evidence/start/VSTART-001.md) |
| VUPD-001 | An update started by hand moves every machine while apps and deploys keep working | use-case | PASS | Every sentence observed on `982a4fc9`, the control included: all 5 machines on the new version after 110 s, 5,678 requests and 28 deploys without a failure. One attempt used. [Evidence](evidence/self_update/VUPD-001.md) |
| VUPD-002 | A cluster finds and installs a new release by itself within a day | liveness | PASS | Every sentence observed on `982a4fc9`, the control included: a new release was installed 71 s and 47 s after it was published, with one request to the source for each interval in the counted window. Outside that window one interval had two requests, after the leader changed by itself on a busy laptop. The check interval was 60 s, as the record asks; a real day was not waited. [Evidence](evidence/self_update/VUPD-002.md), [readings](../README.md) |
| VUPD-003 | A machine never runs a release it could not verify | invariant | PASS | Every sentence observed on `982a4fc9`, the control included: nine releases refused, each with its reason, no command or SDK name that skips a check, and the good release installed afterwards. [Evidence](evidence/self_update/VUPD-003.md), [reading](../README.md) |
| VUPD-004 | A machine whose new version does not start goes back to the old one | use-case | PASS | Every sentence observed on `982a4fc9`, the control included, under two readings. In scenarios (2) to (4) on the laptop none of 65,530 requests and no deploy failed. In scenario (1) on the laptop, at a load of 9 to 24, 24 of 23,995 requests failed, all before the update was started; (1) was run once more on a GitHub runner, where none of 23,644 failed and the machine was back on the old version after 5.8 s. That run used one attempt. [Evidence](evidence/self_update/VUPD-004.md), [readings](../README.md) |
| VUPD-005 | A daemon killed in the middle of an update comes back whole | invariant | PASS | Every sentence observed on `982a4fc9` in six scenarios, the control included: machines were active again 2.5 to 32.2 s after the kill and none of 7,606 requests failed. In (f) the killed leader was back after 2.1 s and led again; no check has yet seen another controller take an update over ([readings](../README.md)). Both attempts were used on 1.2.4. [Evidence](evidence/self_update/VUPD-005.md) |
| VNET-004 | Machines reach each other on a host that confines the `wg` program | use-case | PASS | Sentences (1), (3), (4) and (5) observed on `982a4fc9`, on GitHub's Ubuntu 26.04 runners with the profile in force; the control (the build before the fix) failed (1): 0 of 6 pairs of pods answered. In (4) a 1.2.4 cluster moved to 1.2.5 in 7.8 s with a connection between pods on two machines open: 314 lines came back and none was missing. Sentence (2) is left out by its own text until NCA no longer uses the `wg` program. [Evidence](evidence/network/VNET-004.md) |
