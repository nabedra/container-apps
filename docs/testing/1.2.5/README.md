# What 1.2.5 does to earlier records

`nca setup` replaces `nca install` and `nca init`, and `nca join` installs the daemon itself. On 2026-12-21 the owner had the records that name the old commands changed. [RUBRIC-FREEZE.sha256](../RUBRIC-FREEZE.sha256) was updated with them.

On a version before 1.2.5, read `nca setup` in these records as `nca install` followed by `nca init`. A verdict recorded for one of them describes the version it was observed on and stays where it is. Evidence, and the scripts that made it, were not edited.

## Changed in meaning: check again on 1.2.5

Verdicts of 2026-12-22, before the speed work for 1.2.5 is merged. Every record is checked once more on the commit that ships.

| Record | What changed | On 1.2.5 | What was seen |
|---|---|---|---|
| COR-001 Install on a host with only Docker | There is no installed daemon without a cluster any more. `nca setup` installs, starts and creates. | FAIL | On a host with only Docker, `nca setup` exits 1: it needs the `wg` program. With `wireguard-tools` installed every item held within 3.5 s and the control was caught. VSET-001 and VLINK-001 ask for exactly this refusal, so COR-001 cannot pass before NCA sets WireGuard up itself ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/COR-001.md) |
| COR-004 Missing host prerequisites are refused by name | Two commands check the host, not three. A refused setup also writes no unit. | PASS | Every sentence observed, the control included: on virtual machines at `5b6b96b6` and on GitHub runners at `3b5e15ad`, one job for each of the five items. [Evidence](daemon/evidence/recheck/COR-004.md) |
| COR-007 Init creates a one-voter cluster | It starts from a machine without a daemon. | PASS | Every sentence of the pass criteria observed on a machine container at `5b6b96b6` and on a GitHub runner at `3b5e15ad`, with a control. Two sentences of the specification are read in [readings](READINGS.md). [Evidence](daemon/evidence/recheck/COR-007.md) |
| COR-210 Rollout order follows the volume type | Changed on 2026-12-22, by the owner's decision: a rollout starts every new pod that fits at once, not one at a time. The 10 s a new pod must stay healthy, and stop-then-start for persistent volumes, are unchanged. | PENDING | No check has run on the changed product. |
| EDGE-003 Init or join on enrolled machine refused | `nca setup` is refused when it is given an option that describes a new cluster. Without one it is IDM-001's. | PASS | 258 assertions held at `5b6b96b6` and the control failed on the cluster ID. Two command lines that the argument parser rejects name no cluster ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/EDGE-003.md) |
| IDM-001 nca setup run twice changes nothing | Was `nca install`. The second run also names the cluster. | PASS | Every sentence observed, the control included: on machine containers at `5b6b96b6` and on a GitHub runner at `3b5e15ad`. A machine that has updated itself, which has a second unit, was not run. [Evidence](daemon/evidence/recheck/IDM-001.md) |
| PERF-001 Binary size and install footprint | One command in place of two. On 2026-12-23, by the owner's decision, the bound on the binary went from 32 MiB to 40 MB. The bounds against k3s and Nomad are unchanged. | FAIL | The binary is 42.4 MiB against 32 MiB and 0.60 times k3s against 0.5; on a stock host `nca setup` needs `wireguard-tools`. The bound against Nomad holds (0.33). [Evidence](daemon/evidence/recheck/PERF-001.md) |
| REC-002 Binary replaced in place keeps workloads and state | `nca restart` follows the new binary, not `nca install`. | PASS | Every sentence of the pass criteria observed at `5b6b96b6`, the control included. The new binary writes its version into the machine's record ([readings](READINGS.md)). [Evidence](daemon/evidence/recheck/REC-002.md) |
| SEC-020 Foreign host firewall rules left intact | One command in place of two. | PARTIAL_PASS | 133 checks held on machine containers at `5b6b96b6` and the control was caught; the runner was not used. A probe beside the pass criteria showed the specification false in one case: an operator's rule in `DOCKER-USER` that reads like NCA's own is removed. Its fix is part of the speed work. [Evidence](daemon/evidence/recheck/SEC-020.md) |

## Changed in name only

COO-019, COR-008, COR-009, COR-011, COR-070, COR-201, EDGE-001, EDGE-004, EDGE-030, EDGE-031, PERF-004, PERF-024, REC-026, REC-027, REC-028, SEC-017, SEC-032 and PYCOR-024. PERF-004 also says that its image holds the systemd unit, so that it still times the command alone.
