# 1.2.0 public beta review

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| 1.1 baseline | `9b8f5b2` |
| Branch | `release/1.2.0` |
| [Candidate inputs](../CANDIDATE.md) | Local source manifest |
| Review opened | 2026-12-12 |
| Verdict | NOT ACCEPTED |

## Summary

| Guarantees | PASS | FAIL | PENDING | BLOCKED | PARTIAL_PASS |
|---:|---:|---:|---:|---:|---:|
| 31 | 22 | 1 | 0 | 1 | 7 |

## Functional coverage

| Group | Total | Pass | Fail | Pending | Blocked | Partial pass |
|---|---:|---:|---:|---:|---:|---:|
| AWS provider convergence | 1 | 0 | 0 | 0 | 1 | 0 |
| App activation | 1 | 1 | 0 | 0 | 0 | 0 |
| App expiration and recovery | 1 | 1 | 0 | 0 | 0 | 0 |
| App runtime overrides | 1 | 1 | 0 | 0 | 0 | 0 |
| Authorization | 1 | 0 | 0 | 0 | 0 | 1 |
| Autoscaling and metering | 1 | 1 | 0 | 0 | 0 | 0 |
| CPU limits | 1 | 1 | 0 | 0 | 0 | 0 |
| Cluster bootstrap | 1 | 0 | 0 | 0 | 0 | 1 |
| Confidentiality | 1 | 0 | 0 | 0 | 0 | 1 |
| Deployment | 3 | 3 | 0 | 0 | 0 | 0 |
| Deployment cost | 1 | 1 | 0 | 0 | 0 | 0 |
| Graceful termination | 1 | 1 | 0 | 0 | 0 | 0 |
| Infrastructure responder authorization | 1 | 0 | 0 | 0 | 0 | 1 |
| Infrastructure responder execution | 1 | 1 | 0 | 0 | 0 | 0 |
| Manual job runs | 1 | 1 | 0 | 0 | 0 | 0 |
| Memory limits | 1 | 0 | 0 | 0 | 0 | 1 |
| Network isolation | 1 | 1 | 0 | 0 | 0 | 0 |
| Offline upgrade | 1 | 1 | 0 | 0 | 0 | 0 |
| Ordinary event jobs | 1 | 1 | 0 | 0 | 0 | 0 |
| Placement | 1 | 1 | 0 | 0 | 0 | 0 |
| Release latency | 1 | 0 | 1 | 0 | 0 | 0 |
| Retained volume disposition | 1 | 0 | 0 | 0 | 0 | 1 |
| Scheduled job runs | 1 | 1 | 0 | 0 | 0 | 0 |
| Service continuity | 1 | 1 | 0 | 0 | 0 | 0 |
| Service discovery | 1 | 1 | 0 | 0 | 0 | 0 |
| Volume backing and slot ownership | 1 | 0 | 0 | 0 | 0 | 1 |
| Volume request callbacks | 1 | 1 | 0 | 0 | 0 | 0 |
| Worker health | 1 | 1 | 0 | 0 | 0 | 0 |
| Workload files | 1 | 1 | 0 | 0 | 0 | 0 |

## Rubric coverage

| Group | Total | Pass | Fail | Pending | Blocked | Partial pass |
|---|---:|---:|---:|---:|---:|---:|
| coordination | 6 | 3 | 0 | 0 | 0 | 3 |
| jobs | 5 | 4 | 0 | 0 | 0 | 1 |
| lifecycle | 3 | 3 | 0 | 0 | 0 | 0 |
| networking | 3 | 3 | 0 | 0 | 0 | 0 |
| performance | 2 | 1 | 1 | 0 | 0 | 0 |
| recovery | 1 | 1 | 0 | 0 | 0 | 0 |
| resource_management | 7 | 6 | 0 | 0 | 0 | 1 |
| storage | 4 | 1 | 0 | 0 | 1 | 2 |

## Guarantee status

| ID | Functionality | Name | Status | Evidence or next check |
|---|---|---|---|---|
| VDEP-001 | Cluster bootstrap | Only compatible peers and authenticated clients enter the cluster | PARTIAL_PASS | [Evidence](evidence/coordination/VDEP-001.md) |
| VDEP-002 | Deployment | Mixed declarations change together or leave no trace | PASS | [Evidence](evidence/coordination/VDEP-002.md) |
| VDEP-003 | Deployment | Only the reviewed graph and image pins may be committed | PASS | [Evidence](evidence/coordination/VDEP-003.md) |
| VDEP-004 | Deployment | Retried writes and identical declarations never duplicate a revision | PASS | [Evidence](evidence/coordination/VDEP-004.md) |
| VDEP-005 | Authorization | Every API and indirect deploy effect respects its scope | PARTIAL_PASS | [Evidence](evidence/coordination/VDEP-005.md) |
| VDEP-006 | Confidentiality | Cluster outputs cannot reveal credentials or secret payloads | PARTIAL_PASS | [Evidence](evidence/coordination/VDEP-006.md) |
| VLIFE-001 | App activation | One execution clock per app activation | PASS | [Evidence](evidence/lifecycle/VLIFE-001.md) |
| VLIFE-002 | App runtime overrides | Committed override and activation order decide expiry races | PASS | [Evidence](evidence/lifecycle/VLIFE-002.md) |
| VLIFE-003 | App expiration and recovery | Expiry suspends execution through leader loss and worker partitions | PASS | [Evidence](evidence/lifecycle/VLIFE-003.md) |
| VMIG-001 | Offline upgrade | Conversion preserves identities and refuses ambiguous ownership | PASS | [Evidence](evidence/recovery/VMIG-001.md) |
| VNET-001 | Network isolation | Only current outgoing grants authorize traffic | PASS | [Evidence](evidence/networking/VNET-001.md) |
| VNET-002 | Service discovery | Each slot publishes only its current ready serving owner | PASS | [Evidence](evidence/networking/VNET-002.md) |
| VNET-003 | Service continuity | Healthy releases keep serving while bad releases halt safely | PASS | [Evidence](evidence/networking/VNET-003.md) |
| VPERF-001 | Release latency | Common operations stay within the release latency budget | FAIL | [Evidence](evidence/performance/VPERF-001.md) Leader app reads exceeded the 1.10 limit at 1.127 times baseline. |
| VPERF-002 | Deployment cost | A preview has no durable cost and batch writes use one commit | PASS | [Evidence](evidence/performance/VPERF-002.md) |
| VPOD-001 | Placement | Every allocation fits one eligible machine | PASS | [Evidence](evidence/resource_management/VPOD-001.md) |
| VPOD-002 | CPU limits | Per-pod CPU caps and contention weights | PASS | [Evidence](evidence/resource_management/VPOD-002.md) |
| VPOD-003 | Memory limits | Per-pod memory caps and observable OOM recovery | PARTIAL_PASS | [Evidence](evidence/resource_management/VPOD-003.md) |
| VPOD-004 | Autoscaling and metering | Reservations are the denominator for scaling and reserved usage | PASS | [Evidence](evidence/resource_management/VPOD-004.md) |
| VPOD-005 | Worker health | Portless workers become ready without a listener | PASS | [Evidence](evidence/resource_management/VPOD-005.md) |
| VPOD-006 | Graceful termination | Signal-relative grace protects traffic and ownership | PASS | [Evidence](evidence/resource_management/VPOD-006.md) |
| VPOD-007 | Workload files | Workloads receive immutable file snapshots and secret files are cleaned up | PASS | [Evidence](evidence/resource_management/VPOD-007.md) |
| VRUN-001 | Manual job runs | A manual request has one durable run with an inspectable attempt history | PASS | [Evidence](evidence/jobs/VRUN-001.md) |
| VRUN-002 | Scheduled job runs | Each scheduled instant has one durable overlap decision | PASS | [Evidence](evidence/jobs/VRUN-002.md) |
| VRUN-003 | Ordinary event jobs | Committed event lineage controls run admission and retries | PASS | [Evidence](evidence/jobs/VRUN-003.md) |
| VRUN-004 | Infrastructure responder authorization | Only a designated responder can hold action-scoped authority | PARTIAL_PASS | [Evidence](evidence/jobs/VRUN-004.md) |
| VRUN-005 | Infrastructure responder execution | Responder families run concurrently within reserved controller capacity | PASS | [Evidence](evidence/jobs/VRUN-005.md) |
| VVOL-001 | Volume backing and slot ownership | Each slot keeps its declared backing and exclusive writer | PARTIAL_PASS | [Evidence](evidence/storage/VVOL-001.md) |
| VVOL-002 | Retained volume disposition | A retained volume can be claimed once for adoption or confirmed disposal | PARTIAL_PASS | [Evidence](evidence/storage/VVOL-002.md) |
| VVOL-003 | Volume request callbacks | A completion can advance only its current durable operation | PASS | [Evidence](evidence/storage/VVOL-003.md) |
| VVOL-004 | AWS provider convergence | The packaged AWS responder converges through retries and failover | BLOCKED | [Evidence](evidence/storage/VVOL-004.md) |
