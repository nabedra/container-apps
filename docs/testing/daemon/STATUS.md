# Correctness Review: daemon and CLI (`nca`)

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Commit | 15e0b60c2881e73491b5a976dd953fbdf8e2cfa1 (PR1 implementation evidence baseline) |
| Branch | impl/integration |
| Reviewed at | 2026-12-06, PR1 implementation review |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🟠 UNVERIFIED |
|---:|---:|---:|---:|
| 384 | 4 | 0 | 380 |

By type: 158 use-case, 182 invariant, 44 liveness.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Unverified |
|---|---:|---:|---:|---:|
| Installation and daemon lifecycle | 16 | 0 | 0 | 16 |
| Cluster bootstrap and enrolment | 17 | 0 | 0 | 17 |
| Membership and failure detection | 10 | 0 | 0 | 10 |
| Consensus and replicated state | 27 | 0 | 0 | 27 |
| Machine management | 20 | 0 | 0 | 20 |
| Admin API | 22 | 0 | 0 | 22 |
| CLI | 4 | 0 | 0 | 4 |
| Blueprint management | 19 | 0 | 0 | 19 |
| App and pod lifecycle | 20 | 0 | 0 | 20 |
| Scheduling and placement | 21 | 0 | 0 | 21 |
| Rolling updates | 9 | 0 | 0 | 9 |
| Health checks and lifecycle hooks | 6 | 0 | 0 | 6 |
| Container runtime and images | 18 | 0 | 0 | 18 |
| Machine reconciliation | 20 | 0 | 0 | 20 |
| Failure handling and rescheduling | 8 | 0 | 0 | 8 |
| Pod networking | 10 | 0 | 0 | 10 |
| Service discovery | 5 | 0 | 0 | 5 |
| Network policy | 8 | 0 | 0 | 8 |
| Ingress and routes | 12 | 0 | 0 | 12 |
| Storage and volumes | 11 | 0 | 0 | 11 |
| Secrets | 8 | 0 | 0 | 8 |
| Authentication and authorization | 12 | 0 | 0 | 12 |
| Jobs | 10 | 0 | 0 | 10 |
| Crons | 15 | 2 | 0 | 13 |
| Events | 9 | 1 | 0 | 8 |
| Webhooks | 14 | 1 | 0 | 13 |
| Pod autoscaling | 5 | 0 | 0 | 5 |
| Machine autoscaling | 10 | 0 | 0 | 10 |
| Cells | 3 | 0 | 0 | 3 |
| Backup and restore | 8 | 0 | 0 | 8 |
| Observability | 7 | 0 | 0 | 7 |
| **Total** | **384** | **4** | **0** | **380** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Unverified |
|---|---:|---:|---:|---:|
| [Correctness](rubrics/correctness.csv) | 127 | 0 | 0 | 127 |
| [Coordination](rubrics/coordination.csv) | 19 | 0 | 0 | 19 |
| [Concurrency](rubrics/concurrency.csv) | 21 | 0 | 0 | 21 |
| [Idempotency](rubrics/idempotency.csv) | 14 | 0 | 0 | 14 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 36 | 1 | 0 | 35 |
| [Recovery](rubrics/recovery.csv) | 28 | 2 | 0 | 26 |
| [Security](rubrics/security.csv) | 43 | 0 | 0 | 43 |
| [Resource management](rubrics/resource_management.csv) | 23 | 1 | 0 | 22 |
| [Scalability](rubrics/scalability.csv) | 17 | 0 | 0 | 17 |
| [Performance](rubrics/performance.csv) | 24 | 0 | 0 | 24 |
| [Edge cases](rubrics/edge_cases.csv) | 32 | 0 | 0 | 32 |
| **Total** | **384** | **4** | **0** | **380** |

## 4. Guarantee status

Evidence links in the table identify the review and run for each recorded result.

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| COR-001 | use-case | Installation and daemon lifecycle | Install on a host with only Docker | 🟠 UNVERIFIED | none |
| COR-002 | use-case | Installation and daemon lifecycle | Uninstall removes the unit and keeps data | 🟠 UNVERIFIED | none |
| COR-003 | use-case | Installation and daemon lifecycle | Daemon control commands spare workloads | 🟠 UNVERIFIED | none |
| COR-004 | use-case | Installation and daemon lifecycle | Missing host prerequisites are refused by name | 🟠 UNVERIFIED | none |
| COR-005 | invariant | Installation and daemon lifecycle | Daemon never needs Python at runtime | 🟠 UNVERIFIED | none |
| COR-006 | invariant | Installation and daemon lifecycle | No cloud provider dependency at runtime | 🟠 UNVERIFIED | none |
| COR-007 | use-case | Cluster bootstrap and enrolment | Init creates a one-voter cluster | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-007.md) |
| COR-008 | use-case | Cluster bootstrap and enrolment | Init assigns a block from the pod CIDR | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-008.md) |
| COR-009 | use-case | Cluster bootstrap and enrolment | Init machine serves routes as ingress | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-009.md) |
| COR-010 | use-case | Cluster bootstrap and enrolment | Join enrols a machine through any member | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-010.md) |
| COR-011 | use-case | Cluster bootstrap and enrolment | Three enrolled machines show three voters | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-011.md) |
| COR-012 | use-case | Machine management | Machine list and get report inventory | 🟠 UNVERIFIED | none |
| COR-013 | use-case | Machine management | Label sets one machine label | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-013.md) |
| COR-014 | use-case | Machine management | Label change never moves running instances | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-014.md) |
| COR-015 | use-case | Machine management | Cordon blocks new placements only | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-015.md) |
| COR-016 | use-case | Machine management | Drain moves every stateless instance off | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-016.md) |
| COR-017 | use-case | Machine management | Drain keeps an instance bound to its volume | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-017.md) |
| COR-018 | use-case | Machine management | Leave removes a machine for good | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-018.md) |
| COR-019 | liveness | Machine management | Drain and leave finish despite a running job | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-019.md) |
| COR-020 | use-case | Admin API | Errors share one body and code set | 🟠 UNVERIFIED | none |
| COR-021 | use-case | Admin API | Lists page with limit and page_token | 🟠 UNVERIFIED | none |
| COR-022 | use-case | Admin API | ETag and If-Match guard each resource | 🟠 UNVERIFIED | none |
| COR-023 | use-case | Admin API | One blueprint JSON format round-trips | 🟠 UNVERIFIED | none |
| COR-024 | use-case | Admin API | Socket and TLS port serve one API | 🟠 UNVERIFIED | none |
| COR-025 | use-case | CLI | Every --json output is the API body | 🟠 UNVERIFIED | none |
| COR-026 | use-case | CLI | Exit status reports success or failure | 🟠 UNVERIFIED | none |
| COR-027 | use-case | CLI | Contexts select the target cluster | 🟠 UNVERIFIED | none |
| COR-028 | use-case | Blueprint management | Plan reports changes and changes nothing | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-028.md) |
| COR-029 | use-case | Blueprint management | Apply commits exactly one new revision | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-029.md) |
| COR-030 | use-case | Blueprint management | Rollback commits old content as new revision | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-030.md) |
| COR-031 | invariant | Blueprint management | Blueprint history is append-only | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-031.md) |
| COR-032 | invariant | Blueprint management | Nothing is pruned without the flag | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-032.md) |
| COR-033 | invariant | Blueprint management | Prune never deletes a retained volume | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-033.md) |
| COR-034 | use-case | App and pod lifecycle | Two-pod app runs on three machines | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-034.md) |
| COR-035 | use-case | App and pod lifecycle | Stop keeps the spec, start restores it | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-035.md) |
| COR-036 | use-case | App and pod lifecycle | Restart replaces every instance once | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-036.md) |
| COR-037 | use-case | App and pod lifecycle | Delete removes every container of the target | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-037.md) |
| COR-038 | use-case | App and pod lifecycle | Scale keeps ordinals contiguous and stable | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-038.md) |
| COR-039 | use-case | App and pod lifecycle | Pod rollback restores an earlier pod spec | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-039.md) |
| COR-040 | use-case | App and pod lifecycle | Instance states follow one documented sequence | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-040.md) |
| COR-041 | use-case | App and pod lifecycle | Container receives declared command, args and env | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-041.md) |
| COR-042 | invariant | App and pod lifecycle | Dependent pod starts after its dependency | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-042.md) |
| COR-043 | invariant | App and pod lifecycle | Pod generation numbers are never reused | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-043.md) |
| COR-044 | use-case | Scheduling and placement | Placement honours every requested resource | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-044.md) |
| COR-045 | use-case | Scheduling and placement | Pack and spread distribute replicas | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-045.md) |
| COR-046 | invariant | Scheduling and placement | Isolation level holds on every machine | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-046.md) |
| COR-047 | invariant | Scheduling and placement | Selectors and cells restrict eligible machines | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-047.md) |
| COR-048 | invariant | Scheduling and placement | Distinct machines never co-locate replicas | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-048.md) |
| COR-049 | use-case | Scheduling and placement | Most constrained pods are placed first | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-049.md) |
| COR-050 | use-case | Scheduling and placement | Unschedulable instance stays pending with reason | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-050.md) |
| COR-051 | use-case | Rolling updates | Stateless update surges by one | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-051.md) |
| COR-052 | use-case | Rolling updates | Stateful update replaces one ordinal at a time | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-052.md) |
| COR-053 | invariant | Rolling updates | Failing new generation keeps old serving | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-053.md) |
| COR-054 | use-case | Health checks and lifecycle hooks | Readiness check sets the Ready status | 🟠 UNVERIFIED | none |
| COR-055 | use-case | Health checks and lifecycle hooks | Liveness failures restart the container | 🟠 UNVERIFIED | none |
| COR-056 | use-case | Health checks and lifecycle hooks | Startup check holds off other checks | 🟠 UNVERIFIED | none |
| COR-057 | use-case | Health checks and lifecycle hooks | Probe kinds decide pass and fail | 🟠 UNVERIFIED | none |
| COR-058 | use-case | Health checks and lifecycle hooks | Hooks run in order within their timers | 🟠 UNVERIFIED | none |
| COR-059 | invariant | Container runtime and images | Image tag pinned to one digest per generation | 🟠 UNVERIFIED | none |
| COR-060 | use-case | Container runtime and images | Image resolve reports the current digest | 🟠 UNVERIFIED | none |
| COR-061 | use-case | Container runtime and images | Private registry credentials authenticate pulls | 🟠 UNVERIFIED | none |
| COR-062 | use-case | Container runtime and images | Instance logs read and follow | 🟠 UNVERIFIED | none |
| COR-063 | use-case | Container runtime and images | Replaced container's last output stays readable | 🟠 UNVERIFIED | none |
| COR-064 | use-case | Container runtime and images | Exec runs a command in an instance | 🟠 UNVERIFIED | none |
| COR-065 | use-case | Machine reconciliation | Containers carry labels naming their allocation | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-065.md) |
| COR-066 | invariant | Machine reconciliation | Machine starts only its listed allocations | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-066.md) |
| COR-067 | invariant | Machine reconciliation | Containers without nca labels are untouched | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-067.md) |
| COR-068 | liveness | Machine reconciliation | Missing or exited listed container runs again | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-068.md) |
| COR-069 | liveness | Machine reconciliation | Unlisted labelled container is removed | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-069.md) |
| COR-070 | use-case | Pod networking | Instance address comes from its machine's block | 🟠 UNVERIFIED | none |
| COR-071 | use-case | Pod networking | Pod traffic keeps its source address | 🟠 UNVERIFIED | none |
| COR-072 | use-case | Pod networking | Pods reach destinations outside the cluster | 🟠 UNVERIFIED | none |
| COR-073 | use-case | Pod networking | Overlay carries full-size packets | 🟠 UNVERIFIED | none |
| COR-074 | use-case | Service discovery | Service name answers exactly the ready instances | 🟠 UNVERIFIED | none |
| COR-075 | use-case | Service discovery | Ordinal name answers one instance regardless of readiness | 🟠 UNVERIFIED | none |
| COR-076 | use-case | Service discovery | Other names go to the host resolver | 🟠 UNVERIFIED | none |
| COR-077 | use-case | Network policy | Same-app traffic allowed on every port | 🟠 UNVERIFIED | none |
| COR-078 | use-case | Network policy | Connection opens the flow it names | 🟠 UNVERIFIED | none |
| COR-079 | use-case | Ingress and routes | Route serves its domain and path everywhere | 🟠 UNVERIFIED | none |
| COR-080 | use-case | Ingress and routes | HTTPS mode follows the route field | 🟠 UNVERIFIED | none |
| COR-081 | invariant | Ingress and routes | Ingress forwards only to ready instances | 🟠 UNVERIFIED | none |
| COR-082 | use-case | Ingress and routes | Rolling update serves with no failed request | 🟠 UNVERIFIED | none |
| COR-083 | use-case | Ingress and routes | Ingress passes the client address | 🟠 UNVERIFIED | none |
| COR-084 | use-case | Ingress and routes | WebSocket and streamed responses pass through | 🟠 UNVERIFIED | none |
| COR-085 | use-case | Storage and volumes | Persistent volume survives instance replacement | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-085.md) |
| COR-086 | use-case | Storage and volumes | Ephemeral and memory volumes start empty | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-086.md) |
| COR-087 | use-case | Storage and volumes | Volume scope decides who shares data | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-087.md) |
| COR-088 | use-case | Storage and volumes | Hostpath driver mounts an operator path | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-088.md) |
| COR-089 | use-case | Storage and volumes | Mounts honour path and read_only | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-089.md) |
| COR-090 | use-case | Storage and volumes | Retain decides whether data outlives deletion | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-090.md) |
| COR-091 | use-case | Storage and volumes | Resize keeps data and running instances | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-091.md) |
| COR-092 | use-case | Jobs | Job runs to completion | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-092.md) |
| COR-093 | invariant | Jobs | Job attempts are distinct and bounded | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-093.md) |
| COR-094 | use-case | Jobs | Timed out attempt is stopped and counted | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-094.md) |
| COR-095 | use-case | Jobs | Cancel ends a run with no retry | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-095.md) |
| COR-096 | use-case | Jobs | Run logs readable per attempt | 🟠 UNVERIFIED | none |
| COR-097 | use-case | Crons | Each occurrence fires once on time | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-097.md) |
| COR-098 | use-case | Crons | Allow policy lets runs overlap | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-098.md) |
| COR-099 | invariant | Crons | Forbid skips while a run is active | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-099.md) |
| COR-100 | invariant | Crons | Replace stops the old run before starting | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-100.md) |
| COR-101 | use-case | Crons | Manual run starts one run now | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-101.md) |
| COR-102 | invariant | Crons | Paused cron fires nothing and never backfills | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-102.md) |
| COR-103 | use-case | Events | App pod and blueprint events follow causes | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-103.md) |
| COR-104 | use-case | Events | Volume route job and capacity events follow causes | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-104.md) |
| COR-105 | use-case | Events | Machine cell and daemon events follow causes | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-105.md) |
| COR-106 | use-case | Events | Event list filters by type and cursor | 🟠 UNVERIFIED | none |
| COR-107 | invariant | Events | Event order is commit order everywhere | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-107.md) |
| COR-108 | liveness | Events | Watch streams every new event | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-108.md) |
| COR-109 | liveness | Webhooks | Subscribed events reach the receiver in order | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-109.md) |
| COR-110 | use-case | Webhooks | Delivery follows the current subscription | 🟠 UNVERIFIED | [PR1 evidence](evidence/correctness/COR-110.md#pr1-implementation-review) |
| COR-111 | use-case | Webhooks | Refused sends are retried with backoff | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-111.md) |
| COR-112 | use-case | Webhooks | Test send makes one delivery | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-112.md) |
| COR-113 | use-case | Webhooks | Daemon webhook delivers its machine's events | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-113.md) |
| COR-114 | invariant | Pod autoscaling | Replicas stay within min and max | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-114.md) |
| COR-115 | invariant | Pod autoscaling | At most one change per cooldown | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-115.md) |
| COR-116 | use-case | Pod autoscaling | Scales toward the target of each metric | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-116.md) |
| COR-117 | use-case | Machine autoscaling | Shortage issues a request with a join token | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-117.md) |
| COR-118 | use-case | Machine autoscaling | Request states follow acknowledge fail and join | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-118.md) |
| COR-119 | use-case | Machine autoscaling | Shrink asks only for an idle drained machine | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-119.md) |
| COR-120 | use-case | Machine autoscaling | Paused policy issues no requests | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-120.md) |
| COR-121 | use-case | Cells | Cell create list and delete | 🟠 UNVERIFIED | none |
| COR-122 | use-case | Cells | Cell status reports its machines and use | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-122.md) |
| COR-123 | use-case | Cells | Cell drain empties every machine in it | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-123.md) |
| COR-124 | use-case | Backup and restore | Backup writes one consistent state copy | 🟠 UNVERIFIED | [Design review](evidence/correctness/COR-124.md) |
| COR-125 | use-case | Observability | Cluster status reports leader and counts | 🟠 UNVERIFIED | none |
| COR-126 | use-case | Observability | Resource totals add up exactly | 🟠 UNVERIFIED | none |
| COR-127 | use-case | Observability | Metrics report usage per instance | 🟠 UNVERIFIED | none |

### Coordination

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| COO-001 | liveness | Membership and failure detection | Joins and leaves reach every live member | 🟠 UNVERIFIED | none |
| COO-002 | invariant | Membership and failure detection | SWIM verdicts never change committed machine records | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-002.md) |
| COO-003 | invariant | Consensus and replicated state | At most one leader per term | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-003.md) |
| COO-004 | invariant | Consensus and replicated state | Acknowledged writes are linearizable | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-004.md) |
| COO-005 | invariant | Consensus and replicated state | Reads through an endpoint see writes made there | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-005.md) |
| COO-006 | use-case | Consensus and replicated state | Writes sent to any machine reach the leader | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-006.md) |
| COO-007 | invariant | Consensus and replicated state | Voters hold identical state at equal positions | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-007.md) |
| COO-008 | invariant | Consensus and replicated state | Batched commands are judged one by one | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-008.md) |
| COO-009 | invariant | Consensus and replicated state | A storage fault fails the whole entry | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-009.md) |
| COO-010 | invariant | Consensus and replicated state | Heartbeats never wait behind bulk traffic | 🟠 UNVERIFIED | none |
| COO-011 | invariant | Consensus and replicated state | Member view matches committed state at its position | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-011.md) |
| COO-012 | invariant | Consensus and replicated state | Voter set shape is fixed | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-012.md) |
| COO-013 | invariant | Consensus and replicated state | Standby promoted only when caught up | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-013.md) |
| COO-014 | liveness | Consensus and replicated state | A leaving voter is replaced by a standby | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-014.md) |
| COO-015 | invariant | Consensus and replicated state | Voter set changes only by operator command | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-015.md) |
| COO-016 | invariant | Consensus and replicated state | Quorum preserved at every voter change | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-016.md) |
| COO-017 | invariant | Consensus and replicated state | Removed voter answers unavailable and never gone | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-017.md) |
| COO-018 | invariant | Consensus and replicated state | Removed voter has no effect on consensus | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-018.md) |
| COO-019 | use-case | Machine management | No operation needs the init machine | 🟠 UNVERIFIED | [Design review](evidence/coordination/COO-019.md) |

### Concurrency

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| CON-001 | invariant | Cluster bootstrap and enrolment | Concurrent joins never exceed token uses | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-001.md) |
| CON-002 | invariant | Machine management | A leave never removes a machine holding allocations | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-002.md) |
| CON-003 | liveness | Machine management | Concurrent drains finish without placing on drained machines | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-003.md) |
| CON-004 | invariant | Admin API | One winner among If-Match writes to a resource | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-004.md) |
| CON-005 | invariant | Admin API | Same-name creates leave exactly one resource | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-005.md) |
| CON-006 | invariant | Blueprint management | One revision-advancing conditional blueprint write per expected revision | 🟠 UNVERIFIED | [PR1 evidence](evidence/concurrency/CON-006.md#pr1-implementation-review) |
| CON-007 | invariant | Blueprint management | An apply racing a scale never mixes writes | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-007.md) |
| CON-008 | invariant | App and pod lifecycle | Concurrent scales settle on the last commit | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-008.md) |
| CON-009 | invariant | App and pod lifecycle | Nothing of a deleted pod survives racing changes | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-009.md) |
| CON-010 | invariant | Scheduling and placement | Stale placements never land on ineligible machines | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-010.md) |
| CON-011 | invariant | Scheduling and placement | Isolation holds under concurrent placements | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-011.md) |
| CON-012 | invariant | Scheduling and placement | Late or repeated placements never add an owner | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-012.md) |
| CON-013 | invariant | Rolling updates | Only the current generation starts at its digest | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-013.md) |
| CON-014 | invariant | Rolling updates | One surge at most when scales race rollouts | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-014.md) |
| CON-015 | invariant | Rolling updates | A stateful ordinal never has two copies | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-015.md) |
| CON-016 | invariant | Machine reconciliation | Late or reordered view deltas never revive releases | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-016.md) |
| CON-017 | invariant | Machine reconciliation | Stale status reports never touch the current allocation | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-017.md) |
| CON-018 | invariant | Secrets | One secret version per pod generation | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-018.md) |
| CON-019 | invariant | Secrets | Concurrent rotations: the last commit wins | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-019.md) |
| CON-020 | invariant | Crons | Two leaders record one run per occurrence | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-020.md) |
| CON-021 | invariant | Webhooks | Two delivering leaders never move a cursor back | 🟠 UNVERIFIED | [Design review](evidence/concurrency/CON-021.md) |

### Idempotency

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| IDM-001 | use-case | Installation and daemon lifecycle | nca install run twice changes nothing | 🟠 UNVERIFIED | none |
| IDM-002 | invariant | Cluster bootstrap and enrolment | Join retry keeps one identity and charge | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-002.md) |
| IDM-003 | invariant | Machine management | Repeated machine state commands change nothing | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-003.md) |
| IDM-004 | invariant | Admin API | Same key and request replays stored response | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-004.md) |
| IDM-005 | invariant | Admin API | Reused key with another request refused | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-005.md) |
| IDM-006 | invariant | Admin API | Retry commits once across machines and failover | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-006.md) |
| IDM-007 | invariant | Blueprint management | Identical apply adds no revision | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-007.md) |
| IDM-008 | use-case | App and pod lifecycle | Scale to current replica count is a no-op | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-008.md) |
| IDM-009 | invariant | Machine reconciliation | Reconcile over unchanged view does nothing | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-009.md) |
| IDM-010 | invariant | Machine reconciliation | Repeated status report changes nothing | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-010.md) |
| IDM-011 | invariant | Crons | Repeated pause or resume loses no occurrence | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-011.md) |
| IDM-012 | invariant | Webhooks | Redelivered event keeps its event id | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-012.md) |
| IDM-013 | invariant | Machine autoscaling | Repeated acknowledge or fail changes nothing | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-013.md) |
| IDM-014 | invariant | Machine autoscaling | Duplicate on_expand delivery yields one machine | 🟠 UNVERIFIED | [Design review](evidence/idempotency/IDM-014.md) |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| FT-001 | invariant | Installation and daemon lifecycle | SIGKILL of the daemon stops no container | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-001.md) |
| FT-002 | liveness | Installation and daemon lifecycle | Daemon exits when its consensus core stops | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-002.md) |
| FT-003 | liveness | Consensus and replicated state | New leader serves after the leader fails | 🟠 UNVERIFIED | none |
| FT-004 | invariant | Consensus and replicated state | Voter with a stopped core serves nothing | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-004.md) |
| FT-005 | invariant | Consensus and replicated state | Voter with a full disk acknowledges nothing unpersisted | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-005.md) |
| FT-006 | invariant | Consensus and replicated state | Workloads on a voter never cost the leader | 🟠 UNVERIFIED | none |
| FT-007 | liveness | Admin API | Requests without a leader are answered in time | 🟠 UNVERIFIED | none |
| FT-008 | invariant | Admin API | Unavailable is never answered for a committed write | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-008.md) |
| FT-009 | liveness | Rolling updates | Rollout completes after the client disconnects | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-009.md) |
| FT-010 | liveness | Container runtime and images | Failed start is retried in place with backoff | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-010.md) |
| FT-011 | invariant | Container runtime and images | A bad image stays on its machine | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-011.md) |
| FT-012 | invariant | Container runtime and images | Registry outage spares images already present | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-012.md) |
| FT-013 | invariant | Container runtime and images | Runtime outage is never read as no containers | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-013.md) |
| FT-014 | invariant | Container runtime and images | A stalled image pull never blocks its machine | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-014.md) |
| FT-015 | invariant | Machine reconciliation | Quorum loss stops no running instance | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-015.md) |
| FT-016 | liveness | Machine reconciliation | Exited container restarts without any voter | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-016.md) |
| FT-017 | invariant | Machine reconciliation | Full disk on a member stops nothing | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-017.md) |
| FT-018 | invariant | Failure handling and rescheduling | Reallocation waits for the committed unreachable delay | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-018.md) |
| FT-019 | liveness | Failure handling and rescheduling | Stateless instances of a lost machine run elsewhere | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-019.md) |
| FT-020 | invariant | Failure handling and rescheduling | A stateful ordinal never gets a second copy | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-020.md) |
| FT-021 | liveness | Failure handling and rescheduling | Only forced removal frees a lost stateful ordinal | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-021.md) |
| FT-022 | invariant | Failure handling and rescheduling | A partitioned copy is never a second owner | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-022.md) |
| FT-023 | invariant | Failure handling and rescheduling | A leader wall-clock step triggers nothing | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-023.md) |
| FT-024 | invariant | Service discovery | DNS answers from the cached view without voters | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-024.md) |
| FT-025 | invariant | Network policy | Policy enforcement holds without voters | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-025.md) |
| FT-026 | invariant | Ingress and routes | Routes keep answering without voters | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-026.md) |
| FT-027 | invariant | Ingress and routes | Surviving ingress machine keeps serving routes | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-027.md) |
| FT-028 | liveness | Ingress and routes | Route survives losing one backend machine | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-028.md) |
| FT-029 | invariant | Jobs | Job attempt on an unreachable machine is unknown | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-029.md) |
| FT-030 | invariant | Crons | No double fire under leader change and drift | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-030.md) |
| FT-031 | liveness | Crons | Due occurrences survive leader change and drift | 🟢 PASS | [PR1 evidence](evidence/fault_tolerance/FT-031.md#pr1-implementation-review) |
| FT-032 | invariant | Crons | Forbid never overlaps a lost machine's run | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-032.md) |
| FT-033 | liveness | Webhooks | Receiver outage delays events and loses none | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-033.md) |
| FT-034 | liveness | Webhooks | A poison event never blocks later events | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-034.md) |
| FT-035 | liveness | Machine autoscaling | Failed capacity request is reissued | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-035.md) |
| FT-036 | use-case | Observability | Local status answers without a quorum | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/FT-036.md) |

### Recovery

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| REC-001 | invariant | Installation and daemon lifecycle | Daemon restart adopts containers and restarts none | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-001.md) |
| REC-002 | invariant | Installation and daemon lifecycle | Binary replaced in place keeps workloads and state | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-002.md) |
| REC-003 | liveness | Cluster bootstrap and enrolment | Crashed joiner completes its enrolment | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-003.md) |
| REC-004 | liveness | Membership and failure detection | Healed machine becomes eligible again | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-004.md) |
| REC-005 | invariant | Consensus and replicated state | No acknowledged write is lost | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-005.md) |
| REC-006 | invariant | Consensus and replicated state | Crash mid-apply leaves an entry boundary | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-006.md) |
| REC-007 | liveness | Consensus and replicated state | Lagging standby catches up within a minute | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-007.md) |
| REC-008 | liveness | Machine management | Removed machine cleans up and stops on return | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-008.md) |
| REC-009 | liveness | Machine management | Drain resumes after a daemon restart | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-009.md) |
| REC-010 | use-case | Machine management | Forced leave removes a never-joined record | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-010.md) |
| REC-011 | liveness | Scheduling and placement | Pending instance runs once faults stop | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-011.md) |
| REC-012 | liveness | Rolling updates | Rolling update resumes after a leader change | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-012.md) |
| REC-013 | liveness | Container runtime and images | Runtime restart brings every instance back once | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-013.md) |
| REC-014 | invariant | Machine reconciliation | Crash between start and record leaves no duplicate | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-014.md) |
| REC-015 | liveness | Machine reconciliation | Reboot starts stateless instances from the cache | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-015.md) |
| REC-016 | invariant | Machine reconciliation | Stateful starts only after a voter confirms | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-016.md) |
| REC-017 | liveness | Machine reconciliation | View digest mismatch heals with a full view | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-017.md) |
| REC-018 | liveness | Failure handling and rescheduling | Stale copy is removed after a partition heals | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-018.md) |
| REC-019 | liveness | Ingress and routes | Lost ingress proxy is reconfigured and serves | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-019.md) |
| REC-020 | invariant | Storage and volumes | Volume data survives restarts on its home machine | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-020.md) |
| REC-021 | liveness | Crons | Recorded occurrence starts once after leader crash | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-021.md) |
| REC-022 | invariant | Crons | Explicit cutoff records at most one missed occurrence | 🟢 PASS | [PR1 evidence](evidence/recovery/REC-022.md#pr1-implementation-review) |
| REC-023 | invariant | Events | Event watch resumes without a gap | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-023.md) |
| REC-024 | liveness | Webhooks | Webhook resumes from the committed cursor after leader loss | 🟢 PASS | [PR1 evidence](evidence/recovery/REC-024.md#pr1-implementation-review) |
| REC-025 | liveness | Webhooks | Daemon webhook resumes after its daemon restarts | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-025.md) |
| REC-026 | use-case | Backup and restore | Backup then restore reproduces control state | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-026.md) |
| REC-027 | liveness | Backup and restore | Restore after quorum loss runs workloads again | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-027.md) |
| REC-028 | invariant | Backup and restore | Restored cluster fences remnants of the old one | 🟠 UNVERIFIED | [Design review](evidence/recovery/REC-028.md) |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| SEC-001 | invariant | Installation and daemon lifecycle | Host exposes only documented ports | 🟠 UNVERIFIED | none |
| SEC-002 | invariant | Cluster bootstrap and enrolment | No enrolment without a valid join token | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-002.md) |
| SEC-003 | invariant | Cluster bootstrap and enrolment | Revoked join token rejects retries | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-003.md) |
| SEC-004 | invariant | Cluster bootstrap and enrolment | Joiner pins the cluster CA fingerprint | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-004.md) |
| SEC-005 | invariant | Cluster bootstrap and enrolment | Cluster keys reach only recorded machines | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-005.md) |
| SEC-006 | invariant | Membership and failure detection | Forged or replayed gossip changes nothing | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-006.md) |
| SEC-007 | invariant | Admin API | Cluster port speaks only TLS 1.2 or later | 🟠 UNVERIFIED | none |
| SEC-008 | invariant | Admin API | Unauthenticated floods never starve consensus | 🟠 UNVERIFIED | none |
| SEC-009 | invariant | Admin API | Idempotency keys never cross tokens | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-009.md) |
| SEC-010 | invariant | CLI | Remote CLI verifies the cluster CA | 🟠 UNVERIFIED | none |
| SEC-011 | invariant | Container runtime and images | Pod containers get no host privileges | 🟠 UNVERIFIED | none |
| SEC-012 | invariant | Container runtime and images | Pod process count is capped | 🟠 UNVERIFIED | none |
| SEC-013 | invariant | Pod networking | Pod traffic origin cannot be forged | 🟠 UNVERIFIED | none |
| SEC-014 | invariant | Pod networking | Pods cannot reach host-local services | 🟠 UNVERIFIED | none |
| SEC-015 | invariant | Pod networking | Pods cannot inject into overlay ports | 🟠 UNVERIFIED | none |
| SEC-016 | invariant | Network policy | Cross-app traffic denied without a Connection | 🟠 UNVERIFIED | none |
| SEC-017 | invariant | Network policy | Reused pod address inherits no old allow rule | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-017.md) |
| SEC-018 | liveness | Network policy | Deleted Connection stops its traffic within 5 s | 🟠 UNVERIFIED | none |
| SEC-019 | invariant | Network policy | Policy changes never admit a denied flow | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-019.md) |
| SEC-020 | invariant | Network policy | Foreign host firewall rules left intact | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-020.md) |
| SEC-021 | invariant | Storage and volumes | Hostpath volumes confined to safe host paths | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-021.md) |
| SEC-022 | invariant | Secrets | Secret values never pass through arguments | 🟠 UNVERIFIED | none |
| SEC-023 | use-case | Secrets | Deleting a secret removes its value | 🟠 UNVERIFIED | none |
| SEC-024 | use-case | Secrets | Secret reaches containers as named variable | 🟠 UNVERIFIED | none |
| SEC-025 | use-case | Secrets | Rotation rolls out every referencing pod | 🟠 UNVERIFIED | none |
| SEC-026 | invariant | Secrets | No plaintext credentials at rest | 🟠 UNVERIFIED | none |
| SEC-027 | invariant | Secrets | No secret value in any output | 🟠 UNVERIFIED | none |
| SEC-028 | invariant | Authentication and authorization | Requests without a valid token are refused | 🟠 UNVERIFIED | none |
| SEC-029 | liveness | Authentication and authorization | Token revocation applies within 5 s | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-029.md) |
| SEC-030 | liveness | Authentication and authorization | Role changes apply within 5 s | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-030.md) |
| SEC-031 | invariant | Authentication and authorization | Join token refused outside enrolment | 🟠 UNVERIFIED | none |
| SEC-032 | invariant | Authentication and authorization | Token secret shown once and stored hashed | 🟠 UNVERIFIED | none |
| SEC-033 | invariant | Authentication and authorization | Read role cannot change state | 🟠 UNVERIFIED | none |
| SEC-034 | use-case | Authentication and authorization | Custom roles grant only listed permissions | 🟠 UNVERIFIED | none |
| SEC-035 | invariant | Authentication and authorization | Local socket restricted to root | 🟠 UNVERIFIED | none |
| SEC-036 | invariant | Authentication and authorization | Peer API admits only cluster certificates | 🟠 UNVERIFIED | none |
| SEC-037 | use-case | Authentication and authorization | Issued certificates pass strict X.509 verification | 🟠 UNVERIFIED | none |
| SEC-038 | invariant | Authentication and authorization | Cluster certificates never lapse in service | 🟠 UNVERIFIED | none |
| SEC-039 | invariant | Webhooks | Webhook deliveries are signed and verifiable | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-039.md) |
| SEC-040 | invariant | Webhooks | Webhook URLs cannot target daemon endpoints | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-040.md) |
| SEC-041 | invariant | Backup and restore | Backup is admin-only and created 0600 | 🟠 UNVERIFIED | [Design review](evidence/security/SEC-041.md) |
| SEC-042 | invariant | Observability | Security actions leave an audit trail | 🟠 UNVERIFIED | none |
| SEC-043 | invariant | Observability | Repeated authentication failures are reported | 🟠 UNVERIFIED | none |

### Resource management

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| RES-001 | invariant | Installation and daemon lifecycle | Daemon footprint does not grow under churn | 🟠 UNVERIFIED | none |
| RES-002 | invariant | Consensus and replicated state | Replicated log compacted so voter disk stays bounded | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-002.md) |
| RES-003 | invariant | Machine management | Allocatable equals capacity minus fixed reservation | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-003.md) |
| RES-004 | invariant | Machine management | Leave and uninstall leave no network residue | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-004.md) |
| RES-005 | invariant | Admin API | Idempotency keys expire after 24 hours | 🟠 UNVERIFIED | none |
| RES-006 | invariant | App and pod lifecycle | No leaked reservation after any release path | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-006.md) |
| RES-007 | liveness | App and pod lifecycle | App delete leaves no network or volume orphans | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-007.md) |
| RES-008 | invariant | App and pod lifecycle | App quota is never exceeded | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-008.md) |
| RES-009 | invariant | Scheduling and placement | Reservations never exceed allocatable even from stale leaders | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-009.md) |
| RES-010 | invariant | Scheduling and placement | CPU requests rounded up to whole millicores | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-010.md) |
| RES-011 | invariant | Scheduling and placement | Exactly one capacity event per shortage | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-011.md) |
| RES-012 | use-case | Container runtime and images | Memory limit enforced and kill reported | 🟠 UNVERIFIED | none |
| RES-013 | use-case | Container runtime and images | CPU use throttled to its limit | 🟠 UNVERIFIED | none |
| RES-014 | invariant | Container runtime and images | Unused images and stopped containers are collected | 🟠 UNVERIFIED | none |
| RES-015 | invariant | Container runtime and images | Container log storage is capped per container | 🟠 UNVERIFIED | none |
| RES-016 | invariant | Machine reconciliation | No physical overcommit from stale copies on rejoin | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-016.md) |
| RES-017 | invariant | Pod networking | Address blocks and instance addresses never collide | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-017.md) |
| RES-018 | invariant | Storage and volumes | Retained volumes stay listed until deleted | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-018.md) |
| RES-019 | invariant | Jobs | Job run logs bounded in size and age | 🟠 UNVERIFIED | none |
| RES-020 | invariant | Events | Event log trimmed never past webhook cursors | 🟢 PASS | [PR1 evidence](evidence/resource_management/RES-020.md#pr1-implementation-review) |
| RES-021 | invariant | Machine autoscaling | Capacity requests cover each shortage at most once | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-021.md) |
| RES-022 | invariant | Machine autoscaling | Scale-down never terminates busy machines or voters | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-022.md) |
| RES-023 | invariant | Machine autoscaling | Expansion never exceeds max_machines | 🟠 UNVERIFIED | [Design review](evidence/resource_management/RES-023.md) |

### Scalability

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| SCA-001 | invariant | Membership and failure detection | Membership traffic per probe bounded at any size | 🟠 UNVERIFIED | none |
| SCA-002 | liveness | Membership and failure detection | Crash detected everywhere within logarithmic periods | 🟠 UNVERIFIED | none |
| SCA-003 | invariant | Membership and failure detection | No false removal at 2000 members under loss | 🟠 UNVERIFIED | [Design review](evidence/scalability/SCA-003.md) |
| SCA-004 | invariant | Membership and failure detection | Join member-list pull bounded | 🟠 UNVERIFIED | none |
| SCA-005 | invariant | Consensus and replicated state | Plain members hold no replicated log | 🟠 UNVERIFIED | none |
| SCA-006 | invariant | Consensus and replicated state | State store and backup grow linearly | 🟠 UNVERIFIED | none |
| SCA-007 | use-case | Admin API | Admin API p99 under 1 s at size | 🟠 UNVERIFIED | none |
| SCA-008 | invariant | Admin API | Lists paginate at size without gaps or repeats | 🟠 UNVERIFIED | none |
| SCA-009 | invariant | Blueprint management | Small-change commit latency independent of totals | 🟠 UNVERIFIED | none |
| SCA-010 | liveness | Scheduling and placement | 5000 instances placed within 60 s | 🟠 UNVERIFIED | none |
| SCA-011 | invariant | Scheduling and placement | Scheduler and capacity passes linear in size | 🟠 UNVERIFIED | none |
| SCA-012 | invariant | Scheduling and placement | No invariant broken at size under churn | 🟠 UNVERIFIED | [Design review](evidence/scalability/SCA-012.md) |
| SCA-013 | liveness | Machine reconciliation | Observed state converges within 60 s at size | 🟠 UNVERIFIED | [Design review](evidence/scalability/SCA-013.md) |
| SCA-014 | invariant | Machine reconciliation | Machine view bounded by what its pods reach | 🟠 UNVERIFIED | none |
| SCA-015 | invariant | Machine reconciliation | Member connections bounded whatever the cluster size | 🟠 UNVERIFIED | none |
| SCA-016 | invariant | Pod networking | Overlay entries follow reachable peers only | 🟠 UNVERIFIED | none |
| SCA-017 | invariant | Events | Large event backlog streams in bounded memory | 🟠 UNVERIFIED | none |

### Performance

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PERF-001 | use-case | Installation and daemon lifecycle | Binary size and install footprint | 🟠 UNVERIFIED | none |
| PERF-002 | use-case | Installation and daemon lifecycle | Idle member memory and CPU versus agents | 🟠 UNVERIFIED | none |
| PERF-003 | use-case | Installation and daemon lifecycle | Idle voter memory and CPU versus servers | 🟠 UNVERIFIED | none |
| PERF-004 | use-case | Cluster bootstrap and enrolment | Time to init a cluster and join machines | 🟠 UNVERIFIED | none |
| PERF-005 | use-case | Membership and failure detection | Crash suspicion time versus Nomad and Swarm | 🟠 UNVERIFIED | none |
| PERF-006 | use-case | Membership and failure detection | Idle membership traffic per machine | 🟠 UNVERIFIED | none |
| PERF-007 | use-case | Consensus and replicated state | Leader failover gap seen by a client | 🟠 UNVERIFIED | none |
| PERF-008 | use-case | Admin API | Admin API read and write latency | 🟠 UNVERIFIED | none |
| PERF-009 | use-case | Admin API | Mixed mutation load on a small cluster | 🟠 UNVERIFIED | none |
| PERF-010 | use-case | Blueprint management | SDK apply round trip from a laptop | 🟠 UNVERIFIED | none |
| PERF-011 | use-case | App and pod lifecycle | Pod startup latency with a cached image | 🟠 UNVERIFIED | none |
| PERF-012 | use-case | App and pod lifecycle | Scale from 1 to 50 replicas | 🟠 UNVERIFIED | none |
| PERF-013 | use-case | Scheduling and placement | Placement throughput against the k3s scheduler | 🟠 UNVERIFIED | none |
| PERF-014 | use-case | Rolling updates | Rolling update duration for six replicas | 🟠 UNVERIFIED | none |
| PERF-015 | use-case | Failure handling and rescheduling | Lost machine's stateless instances serve elsewhere | 🟠 UNVERIFIED | none |
| PERF-016 | use-case | Pod networking | Overlay throughput and latency versus host | 🟠 UNVERIFIED | none |
| PERF-017 | use-case | Service discovery | Pod DNS lookup latency | 🟠 UNVERIFIED | none |
| PERF-018 | use-case | Ingress and routes | Ingress overhead against the proxy alone | 🟠 UNVERIFIED | none |
| PERF-019 | use-case | Ingress and routes | Route serves a new image after update | 🟠 UNVERIFIED | none |
| PERF-020 | use-case | Jobs | Job start latency versus k3s and Nomad | 🟠 UNVERIFIED | none |
| PERF-021 | use-case | Crons | Cron firing delay with twenty crons | 🟠 UNVERIFIED | none |
| PERF-022 | use-case | Webhooks | Event to webhook delivery latency | 🟠 UNVERIFIED | none |
| PERF-023 | use-case | Pod autoscaling | Autoscaler reaction to a CPU spike | 🟠 UNVERIFIED | none |
| PERF-024 | use-case | Backup and restore | Backup and restore time for a fixed state | 🟠 UNVERIFIED | none |

### Edge cases

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| EDGE-001 | use-case | Cluster bootstrap and enrolment | One-machine cluster needs no second machine | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-001.md) |
| EDGE-002 | use-case | Cluster bootstrap and enrolment | Two-machine cluster uses both machines | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-002.md) |
| EDGE-003 | invariant | Cluster bootstrap and enrolment | Init or join on enrolled machine refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-003.md) |
| EDGE-004 | invariant | Cluster bootstrap and enrolment | Exhausted pod CIDR refuses new joins | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-004.md) |
| EDGE-005 | invariant | Machine management | Leaving the only voter refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-005.md) |
| EDGE-006 | use-case | Machine management | Leaving the machine serving the request | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-006.md) |
| EDGE-007 | use-case | Machine management | Cordoning every machine | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-007.md) |
| EDGE-008 | invariant | Admin API | Out-of-range pagination parameters handled | 🟠 UNVERIFIED | none |
| EDGE-009 | use-case | Admin API | page_token wins over cursor | 🟠 UNVERIFIED | none |
| EDGE-010 | invariant | Blueprint management | Malformed blueprint rejected whole | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-010.md) |
| EDGE-011 | invariant | Blueprint management | Names outside allowed alphabet or length refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-011.md) |
| EDGE-012 | invariant | Blueprint management | Dangling references and dependency cycles refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-012.md) |
| EDGE-013 | invariant | Blueprint management | Conflicting declarations refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-013.md) |
| EDGE-014 | invariant | Blueprint management | Size limits enforced at the boundary | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-014.md) |
| EDGE-015 | use-case | Blueprint management | Empty blueprint and empty lists accepted | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-015.md) |
| EDGE-016 | invariant | Blueprint management | Deleting a referenced resource refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-016.md) |
| EDGE-017 | use-case | Blueprint management | Rollback to a missing revision | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-017.md) |
| EDGE-018 | use-case | App and pod lifecycle | Zero replicas and back | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-018.md) |
| EDGE-019 | use-case | App and pod lifecycle | Deleting an app with running jobs | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-019.md) |
| EDGE-020 | use-case | Scheduling and placement | Pod larger than every machine accepted | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-020.md) |
| EDGE-021 | use-case | Scheduling and placement | More distinct replicas than machines | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-021.md) |
| EDGE-022 | invariant | Scheduling and placement | Machine without free pod address ineligible | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-022.md) |
| EDGE-023 | use-case | Health checks and lifecycle hooks | Single-retry check with long timeout | 🟠 UNVERIFIED | none |
| EDGE-024 | use-case | Storage and volumes | Unsatisfiable volume resize refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-024.md) |
| EDGE-025 | use-case | Authentication and authorization | Token with zero uses or past expiry refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-025.md) |
| EDGE-026 | use-case | Jobs | Job with retries 0 runs one attempt | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-026.md) |
| EDGE-027 | use-case | Jobs | Job without timeout is never stopped | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-027.md) |
| EDGE-028 | use-case | Crons | Calendar edge schedules fire exactly once | 🟠 UNVERIFIED | none |
| EDGE-029 | use-case | Pod autoscaling | Manual scale of an autoscaled pod is clamped | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-029.md) |
| EDGE-030 | invariant | Backup and restore | Restore onto existing state refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-030.md) |
| EDGE-031 | invariant | Backup and restore | Restore from a damaged backup refused | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/EDGE-031.md) |
| EDGE-032 | use-case | Observability | Very long log lines delivered intact | 🟠 UNVERIFIED | none |

## 5. Failed guarantees

No current failures recorded in this review. [Original design findings](DESIGN-REVIEW.md) remain available for the dated snapshot.

## 6. Unverified guarantees

380 records remain UNVERIFIED. The PR1 records below have partial evidence.

- [CON-006](evidence/concurrency/CON-006.md) — Hosted seed 2 stopped at round 798 on an unavailable response and a missing command in the observed log. A full corrected rerun must resolve the same key against the confirmed committed log and still enforce the expected stale conflict and single revision advance.
- [COR-110](evidence/correctness/COR-110.md) — The named mutation is established on the bounded design. An implementation negative control under the same cached-subscription replay scenario has not been recorded.

## 7. Acceptance

| Requirement | Satisfied |
|---|---|
| Every rubric has been evaluated | NO |
| Every guarantee has passed | NO |
| All mandatory evidence exists | NO |
| All evidence matches the reviewed commit and rubric versions | NO |

**Final verdict:** NOT ACCEPTED
