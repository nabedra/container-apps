# What 1.2.5 does to earlier records

`nca setup` replaces `nca install` and `nca init`, and `nca join` installs the daemon itself. On 2026-12-21 the owner had the records that name the old commands changed. [RUBRIC-FREEZE.sha256](../RUBRIC-FREEZE.sha256) was updated with them.

On a version before 1.2.5, read `nca setup` in these records as `nca install` followed by `nca init`. A verdict recorded for one of them describes the version it was observed on and stays where it is. Evidence, and the scripts that made it, were not edited.

## Changed in meaning: check again on 1.2.5

| Record | What changed |
|---|---|
| COR-001 Install on a host with only Docker | There is no installed daemon without a cluster any more. `nca setup` installs, starts and creates. |
| COR-004 Missing host prerequisites are refused by name | Two commands check the host, not three. A refused setup also writes no unit. |
| COR-007 Init creates a one-voter cluster | It starts from a machine without a daemon. |
| COR-210 Rollout order follows the volume type | Changed on 2026-12-22, by the owner's decision: a rollout starts every new pod that fits at once, not one at a time. The 10 s a new pod must stay healthy, and stop-then-start for persistent volumes, are unchanged. |
| EDGE-003 Init or join on enrolled machine refused | `nca setup` is refused when it is given an option that describes a new cluster. Without one it is IDM-001's. |
| IDM-001 nca setup run twice changes nothing | Was `nca install`. The second run also names the cluster. |
| PERF-001 Binary size and install footprint | One command in place of two. |
| REC-002 Binary replaced in place keeps workloads and state | `nca restart` follows the new binary, not `nca install`. |
| SEC-020 Foreign host firewall rules left intact | One command in place of two. |

## Changed in name only

COO-019, COR-008, COR-009, COR-011, COR-070, COR-201, EDGE-001, EDGE-004, EDGE-030, EDGE-031, PERF-004, PERF-024, REC-026, REC-027, REC-028, SEC-017, SEC-032 and PYCOR-024. PERF-004 also says that its image holds the systemd unit, so that it still times the command alone.
