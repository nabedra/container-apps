# Correctness Review: daemon and CLI (`nca`)

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Commit | none: the rubrics exist, no review has been run against any commit |
| Branch | none |
| Reviewed at | not reviewed |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🟠 UNVERIFIED |
|---:|---:|---:|---:|
| 384 | 0 | 0 | 384 |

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
| Crons | 15 | 0 | 0 | 15 |
| Events | 9 | 0 | 0 | 9 |
| Webhooks | 14 | 0 | 0 | 14 |
| Pod autoscaling | 5 | 0 | 0 | 5 |
| Machine autoscaling | 10 | 0 | 0 | 10 |
| Cells | 3 | 0 | 0 | 3 |
| Backup and restore | 8 | 0 | 0 | 8 |
| Observability | 7 | 0 | 0 | 7 |
| **Total** | **384** | **0** | **0** | **384** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Unverified |
|---|---:|---:|---:|---:|
| [Correctness](rubrics/correctness.csv) | 127 | 0 | 0 | 127 |
| [Coordination](rubrics/coordination.csv) | 19 | 0 | 0 | 19 |
| [Concurrency](rubrics/concurrency.csv) | 21 | 0 | 0 | 21 |
| [Idempotency](rubrics/idempotency.csv) | 14 | 0 | 0 | 14 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 36 | 0 | 0 | 36 |
| [Recovery](rubrics/recovery.csv) | 28 | 0 | 0 | 28 |
| [Security](rubrics/security.csv) | 43 | 0 | 0 | 43 |
| [Resource management](rubrics/resource_management.csv) | 23 | 0 | 0 | 23 |
| [Scalability](rubrics/scalability.csv) | 17 | 0 | 0 | 17 |
| [Performance](rubrics/performance.csv) | 24 | 0 | 0 | 24 |
| [Edge cases](rubrics/edge_cases.csv) | 32 | 0 | 0 | 32 |
| **Total** | **384** | **0** | **0** | **384** |

## 4. Guarantee status

Evidence for a guarantee goes in `evidence/<rubric>/<ID>.md`. None exists yet.

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| COR-001 | use-case | Installation and daemon lifecycle | Install on a host with only Docker | 🟠 UNVERIFIED | none |
| COR-002 | use-case | Installation and daemon lifecycle | Uninstall removes the unit and keeps data | 🟠 UNVERIFIED | none |
| COR-003 | use-case | Installation and daemon lifecycle | Daemon control commands spare workloads | 🟠 UNVERIFIED | none |
| COR-004 | use-case | Installation and daemon lifecycle | Missing host prerequisites are refused by name | 🟠 UNVERIFIED | none |
| COR-005 | invariant | Installation and daemon lifecycle | Daemon never needs Python at runtime | 🟠 UNVERIFIED | none |
| COR-006 | invariant | Installation and daemon lifecycle | No cloud provider dependency at runtime | 🟠 UNVERIFIED | none |
| COR-007 | use-case | Cluster bootstrap and enrolment | Init creates a one-voter cluster | 🟠 UNVERIFIED | none |
| COR-008 | use-case | Cluster bootstrap and enrolment | Init assigns a block from the pod CIDR | 🟠 UNVERIFIED | none |
| COR-009 | use-case | Cluster bootstrap and enrolment | Init machine serves routes as ingress | 🟠 UNVERIFIED | none |
| COR-010 | use-case | Cluster bootstrap and enrolment | Join enrols a machine through any member | 🟠 UNVERIFIED | none |
| COR-011 | use-case | Cluster bootstrap and enrolment | Three enrolled machines show three voters | 🟠 UNVERIFIED | none |
| COR-012 | use-case | Machine management | Machine list and get report inventory | 🟠 UNVERIFIED | none |
| COR-013 | use-case | Machine management | Label sets one machine label | 🟠 UNVERIFIED | none |
| COR-014 | use-case | Machine management | Label change never moves running instances | 🟠 UNVERIFIED | none |
| COR-015 | use-case | Machine management | Cordon blocks new placements only | 🟠 UNVERIFIED | none |
| COR-016 | use-case | Machine management | Drain moves every stateless instance off | 🟠 UNVERIFIED | none |
| COR-017 | use-case | Machine management | Drain keeps an instance bound to its volume | 🟠 UNVERIFIED | none |
| COR-018 | use-case | Machine management | Leave removes a machine for good | 🟠 UNVERIFIED | none |
| COR-019 | liveness | Machine management | Drain and leave finish despite a running job | 🟠 UNVERIFIED | none |
| COR-020 | use-case | Admin API | Errors share one body and code set | 🟠 UNVERIFIED | none |
| COR-021 | use-case | Admin API | Lists page with limit and page_token | 🟠 UNVERIFIED | none |
| COR-022 | use-case | Admin API | ETag and If-Match guard each resource | 🟠 UNVERIFIED | none |
| COR-023 | use-case | Admin API | One blueprint JSON format round-trips | 🟠 UNVERIFIED | none |
| COR-024 | use-case | Admin API | Socket and TLS port serve one API | 🟠 UNVERIFIED | none |
| COR-025 | use-case | CLI | Every --json output is the API body | 🟠 UNVERIFIED | none |
| COR-026 | use-case | CLI | Exit status reports success or failure | 🟠 UNVERIFIED | none |
| COR-027 | use-case | CLI | Contexts select the target cluster | 🟠 UNVERIFIED | none |
| COR-028 | use-case | Blueprint management | Plan reports changes and changes nothing | 🟠 UNVERIFIED | none |
| COR-029 | use-case | Blueprint management | Apply commits exactly one new revision | 🟠 UNVERIFIED | none |
| COR-030 | use-case | Blueprint management | Rollback commits old content as new revision | 🟠 UNVERIFIED | none |
| COR-031 | invariant | Blueprint management | Blueprint history is append-only | 🟠 UNVERIFIED | none |
| COR-032 | invariant | Blueprint management | Nothing is pruned without the flag | 🟠 UNVERIFIED | none |
| COR-033 | invariant | Blueprint management | Prune never deletes a retained volume | 🟠 UNVERIFIED | none |
| COR-034 | use-case | App and pod lifecycle | Two-pod app runs on three machines | 🟠 UNVERIFIED | none |
| COR-035 | use-case | App and pod lifecycle | Stop keeps the spec, start restores it | 🟠 UNVERIFIED | none |
| COR-036 | use-case | App and pod lifecycle | Restart replaces every instance once | 🟠 UNVERIFIED | none |
| COR-037 | use-case | App and pod lifecycle | Delete removes every container of the target | 🟠 UNVERIFIED | none |
| COR-038 | use-case | App and pod lifecycle | Scale keeps ordinals contiguous and stable | 🟠 UNVERIFIED | none |
| COR-039 | use-case | App and pod lifecycle | Pod rollback restores an earlier pod spec | 🟠 UNVERIFIED | none |
| COR-040 | use-case | App and pod lifecycle | Instance states follow one documented sequence | 🟠 UNVERIFIED | none |
| COR-041 | use-case | App and pod lifecycle | Container receives declared command, args and env | 🟠 UNVERIFIED | none |
| COR-042 | invariant | App and pod lifecycle | Dependent pod starts after its dependency | 🟠 UNVERIFIED | none |
| COR-043 | invariant | App and pod lifecycle | Pod generation numbers are never reused | 🟠 UNVERIFIED | none |
| COR-044 | use-case | Scheduling and placement | Placement honours every requested resource | 🟠 UNVERIFIED | none |
| COR-045 | use-case | Scheduling and placement | Pack and spread distribute replicas | 🟠 UNVERIFIED | none |
| COR-046 | invariant | Scheduling and placement | Isolation level holds on every machine | 🟠 UNVERIFIED | none |
| COR-047 | invariant | Scheduling and placement | Selectors and cells restrict eligible machines | 🟠 UNVERIFIED | none |
| COR-048 | invariant | Scheduling and placement | Distinct machines never co-locate replicas | 🟠 UNVERIFIED | none |
| COR-049 | use-case | Scheduling and placement | Most constrained pods are placed first | 🟠 UNVERIFIED | none |
| COR-050 | use-case | Scheduling and placement | Unschedulable instance stays pending with reason | 🟠 UNVERIFIED | none |
| COR-051 | use-case | Rolling updates | Stateless update surges by one | 🟠 UNVERIFIED | none |
| COR-052 | use-case | Rolling updates | Stateful update replaces one ordinal at a time | 🟠 UNVERIFIED | none |
| COR-053 | invariant | Rolling updates | Failing new generation keeps old serving | 🟠 UNVERIFIED | none |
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
| COR-065 | use-case | Machine reconciliation | Containers carry labels naming their allocation | 🟠 UNVERIFIED | none |
| COR-066 | invariant | Machine reconciliation | Machine starts only its listed allocations | 🟠 UNVERIFIED | none |
| COR-067 | invariant | Machine reconciliation | Containers without nca labels are untouched | 🟠 UNVERIFIED | none |
| COR-068 | liveness | Machine reconciliation | Missing or exited listed container runs again | 🟠 UNVERIFIED | none |
| COR-069 | liveness | Machine reconciliation | Unlisted labelled container is removed | 🟠 UNVERIFIED | none |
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
| COR-085 | use-case | Storage and volumes | Persistent volume survives instance replacement | 🟠 UNVERIFIED | none |
| COR-086 | use-case | Storage and volumes | Ephemeral and memory volumes start empty | 🟠 UNVERIFIED | none |
| COR-087 | use-case | Storage and volumes | Volume scope decides who shares data | 🟠 UNVERIFIED | none |
| COR-088 | use-case | Storage and volumes | Hostpath driver mounts an operator path | 🟠 UNVERIFIED | none |
| COR-089 | use-case | Storage and volumes | Mounts honour path and read_only | 🟠 UNVERIFIED | none |
| COR-090 | use-case | Storage and volumes | Retain decides whether data outlives deletion | 🟠 UNVERIFIED | none |
| COR-091 | use-case | Storage and volumes | Resize keeps data and running instances | 🟠 UNVERIFIED | none |
| COR-092 | use-case | Jobs | Job runs to completion | 🟠 UNVERIFIED | none |
| COR-093 | invariant | Jobs | Job attempts are distinct and bounded | 🟠 UNVERIFIED | none |
| COR-094 | use-case | Jobs | Timed out attempt is stopped and counted | 🟠 UNVERIFIED | none |
| COR-095 | use-case | Jobs | Cancel ends a run with no retry | 🟠 UNVERIFIED | none |
| COR-096 | use-case | Jobs | Run logs readable per attempt | 🟠 UNVERIFIED | none |
| COR-097 | use-case | Crons | Each occurrence fires once on time | 🟠 UNVERIFIED | none |
| COR-098 | use-case | Crons | Allow policy lets runs overlap | 🟠 UNVERIFIED | none |
| COR-099 | invariant | Crons | Forbid skips while a run is active | 🟠 UNVERIFIED | none |
| COR-100 | invariant | Crons | Replace stops the old run before starting | 🟠 UNVERIFIED | none |
| COR-101 | use-case | Crons | Manual run starts one run now | 🟠 UNVERIFIED | none |
| COR-102 | invariant | Crons | Paused cron fires nothing and never backfills | 🟠 UNVERIFIED | none |
| COR-103 | use-case | Events | App pod and blueprint events follow causes | 🟠 UNVERIFIED | none |
| COR-104 | use-case | Events | Volume route job and capacity events follow causes | 🟠 UNVERIFIED | none |
| COR-105 | use-case | Events | Machine cell and daemon events follow causes | 🟠 UNVERIFIED | none |
| COR-106 | use-case | Events | Event list filters by type and cursor | 🟠 UNVERIFIED | none |
| COR-107 | invariant | Events | Event order is commit order everywhere | 🟠 UNVERIFIED | none |
| COR-108 | liveness | Events | Watch streams every new event | 🟠 UNVERIFIED | none |
| COR-109 | liveness | Webhooks | Subscribed events reach the receiver in order | 🟠 UNVERIFIED | none |
| COR-110 | use-case | Webhooks | Delivery follows the current subscription | 🟠 UNVERIFIED | none |
| COR-111 | use-case | Webhooks | Refused sends are retried with backoff | 🟠 UNVERIFIED | none |
| COR-112 | use-case | Webhooks | Test send makes one delivery | 🟠 UNVERIFIED | none |
| COR-113 | use-case | Webhooks | Daemon webhook delivers its machine's events | 🟠 UNVERIFIED | none |
| COR-114 | invariant | Pod autoscaling | Replicas stay within min and max | 🟠 UNVERIFIED | none |
| COR-115 | invariant | Pod autoscaling | At most one change per cooldown | 🟠 UNVERIFIED | none |
| COR-116 | use-case | Pod autoscaling | Scales toward the target of each metric | 🟠 UNVERIFIED | none |
| COR-117 | use-case | Machine autoscaling | Shortage issues a request with a join token | 🟠 UNVERIFIED | none |
| COR-118 | use-case | Machine autoscaling | Request states follow acknowledge fail and join | 🟠 UNVERIFIED | none |
| COR-119 | use-case | Machine autoscaling | Shrink asks only for an idle drained machine | 🟠 UNVERIFIED | none |
| COR-120 | use-case | Machine autoscaling | Paused policy issues no requests | 🟠 UNVERIFIED | none |
| COR-121 | use-case | Cells | Cell create list and delete | 🟠 UNVERIFIED | none |
| COR-122 | use-case | Cells | Cell status reports its machines and use | 🟠 UNVERIFIED | none |
| COR-123 | use-case | Cells | Cell drain empties every machine in it | 🟠 UNVERIFIED | none |
| COR-124 | use-case | Backup and restore | Backup writes one consistent state copy | 🟠 UNVERIFIED | none |
| COR-125 | use-case | Observability | Cluster status reports leader and counts | 🟠 UNVERIFIED | none |
| COR-126 | use-case | Observability | Resource totals add up exactly | 🟠 UNVERIFIED | none |
| COR-127 | use-case | Observability | Metrics report usage per instance | 🟠 UNVERIFIED | none |

### Coordination

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| COO-001 | liveness | Membership and failure detection | Joins and leaves reach every live member | 🟠 UNVERIFIED | none |
| COO-002 | invariant | Membership and failure detection | SWIM verdicts never change committed machine records | 🟠 UNVERIFIED | none |
| COO-003 | invariant | Consensus and replicated state | At most one leader per term | 🟠 UNVERIFIED | none |
| COO-004 | invariant | Consensus and replicated state | Acknowledged writes are linearizable | 🟠 UNVERIFIED | none |
| COO-005 | invariant | Consensus and replicated state | Reads through an endpoint see writes made there | 🟠 UNVERIFIED | none |
| COO-006 | use-case | Consensus and replicated state | Writes sent to any machine reach the leader | 🟠 UNVERIFIED | none |
| COO-007 | invariant | Consensus and replicated state | Voters hold identical state at equal positions | 🟠 UNVERIFIED | none |
| COO-008 | invariant | Consensus and replicated state | Batched commands are judged one by one | 🟠 UNVERIFIED | none |
| COO-009 | invariant | Consensus and replicated state | A storage fault fails the whole entry | 🟠 UNVERIFIED | none |
| COO-010 | invariant | Consensus and replicated state | Heartbeats never wait behind bulk traffic | 🟠 UNVERIFIED | none |
| COO-011 | invariant | Consensus and replicated state | Member view matches committed state at its position | 🟠 UNVERIFIED | none |
| COO-012 | invariant | Consensus and replicated state | Voter set shape is fixed | 🟠 UNVERIFIED | none |
| COO-013 | invariant | Consensus and replicated state | Standby promoted only when caught up | 🟠 UNVERIFIED | none |
| COO-014 | liveness | Consensus and replicated state | A leaving voter is replaced by a standby | 🟠 UNVERIFIED | none |
| COO-015 | invariant | Consensus and replicated state | Voter set changes only by operator command | 🟠 UNVERIFIED | none |
| COO-016 | invariant | Consensus and replicated state | Quorum preserved at every voter change | 🟠 UNVERIFIED | none |
| COO-017 | invariant | Consensus and replicated state | Removed voter answers unavailable and never gone | 🟠 UNVERIFIED | none |
| COO-018 | invariant | Consensus and replicated state | Removed voter has no effect on consensus | 🟠 UNVERIFIED | none |
| COO-019 | use-case | Machine management | No operation needs the init machine | 🟠 UNVERIFIED | none |

### Concurrency

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| CON-001 | invariant | Cluster bootstrap and enrolment | Concurrent joins never exceed token uses | 🟠 UNVERIFIED | none |
| CON-002 | invariant | Machine management | A leave never removes a machine holding allocations | 🟠 UNVERIFIED | none |
| CON-003 | liveness | Machine management | Concurrent drains finish without placing on drained machines | 🟠 UNVERIFIED | none |
| CON-004 | invariant | Admin API | One winner among If-Match writes to a resource | 🟠 UNVERIFIED | none |
| CON-005 | invariant | Admin API | Same-name creates leave exactly one resource | 🟠 UNVERIFIED | none |
| CON-006 | invariant | Blueprint management | Concurrent applies on one revision: one wins | 🟠 UNVERIFIED | none |
| CON-007 | invariant | Blueprint management | An apply racing a scale never mixes writes | 🟠 UNVERIFIED | none |
| CON-008 | invariant | App and pod lifecycle | Concurrent scales settle on the last commit | 🟠 UNVERIFIED | none |
| CON-009 | invariant | App and pod lifecycle | Nothing of a deleted pod survives racing changes | 🟠 UNVERIFIED | none |
| CON-010 | invariant | Scheduling and placement | Stale placements never land on ineligible machines | 🟠 UNVERIFIED | none |
| CON-011 | invariant | Scheduling and placement | Isolation holds under concurrent placements | 🟠 UNVERIFIED | none |
| CON-012 | invariant | Scheduling and placement | Late or repeated placements never add an owner | 🟠 UNVERIFIED | none |
| CON-013 | invariant | Rolling updates | Only the current generation starts at its digest | 🟠 UNVERIFIED | none |
| CON-014 | invariant | Rolling updates | One surge at most when scales race rollouts | 🟠 UNVERIFIED | none |
| CON-015 | invariant | Rolling updates | A stateful ordinal never has two copies | 🟠 UNVERIFIED | none |
| CON-016 | invariant | Machine reconciliation | Late or reordered view deltas never revive releases | 🟠 UNVERIFIED | none |
| CON-017 | invariant | Machine reconciliation | Stale status reports never touch the current allocation | 🟠 UNVERIFIED | none |
| CON-018 | invariant | Secrets | One secret version per pod generation | 🟠 UNVERIFIED | none |
| CON-019 | invariant | Secrets | Concurrent rotations: the last commit wins | 🟠 UNVERIFIED | none |
| CON-020 | invariant | Crons | Two leaders record one run per occurrence | 🟠 UNVERIFIED | none |
| CON-021 | invariant | Webhooks | Two delivering leaders never move a cursor back | 🟠 UNVERIFIED | none |

### Idempotency

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| IDM-001 | use-case | Installation and daemon lifecycle | nca install run twice changes nothing | 🟠 UNVERIFIED | none |
| IDM-002 | invariant | Cluster bootstrap and enrolment | Join retry keeps one identity and charge | 🟠 UNVERIFIED | none |
| IDM-003 | invariant | Machine management | Repeated machine state commands change nothing | 🟠 UNVERIFIED | none |
| IDM-004 | invariant | Admin API | Same key and request replays stored response | 🟠 UNVERIFIED | none |
| IDM-005 | invariant | Admin API | Reused key with another request refused | 🟠 UNVERIFIED | none |
| IDM-006 | invariant | Admin API | Retry commits once across machines and failover | 🟠 UNVERIFIED | none |
| IDM-007 | invariant | Blueprint management | Identical apply adds no revision | 🟠 UNVERIFIED | none |
| IDM-008 | use-case | App and pod lifecycle | Scale to current replica count is a no-op | 🟠 UNVERIFIED | none |
| IDM-009 | invariant | Machine reconciliation | Reconcile over unchanged view does nothing | 🟠 UNVERIFIED | none |
| IDM-010 | invariant | Machine reconciliation | Repeated status report changes nothing | 🟠 UNVERIFIED | none |
| IDM-011 | invariant | Crons | Repeated pause or resume loses no occurrence | 🟠 UNVERIFIED | none |
| IDM-012 | invariant | Webhooks | Redelivered event keeps its event id | 🟠 UNVERIFIED | none |
| IDM-013 | invariant | Machine autoscaling | Repeated acknowledge or fail changes nothing | 🟠 UNVERIFIED | none |
| IDM-014 | invariant | Machine autoscaling | Duplicate on_expand delivery yields one machine | 🟠 UNVERIFIED | none |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| FT-001 | invariant | Installation and daemon lifecycle | SIGKILL of the daemon stops no container | 🟠 UNVERIFIED | none |
| FT-002 | liveness | Installation and daemon lifecycle | Daemon exits when its consensus core stops | 🟠 UNVERIFIED | none |
| FT-003 | liveness | Consensus and replicated state | New leader serves after the leader fails | 🟠 UNVERIFIED | none |
| FT-004 | invariant | Consensus and replicated state | Voter with a stopped core serves nothing | 🟠 UNVERIFIED | none |
| FT-005 | invariant | Consensus and replicated state | Voter with a full disk acknowledges nothing unpersisted | 🟠 UNVERIFIED | none |
| FT-006 | invariant | Consensus and replicated state | Workloads on a voter never cost the leader | 🟠 UNVERIFIED | none |
| FT-007 | liveness | Admin API | Requests without a leader are answered in time | 🟠 UNVERIFIED | none |
| FT-008 | invariant | Admin API | Unavailable is never answered for a committed write | 🟠 UNVERIFIED | none |
| FT-009 | liveness | Rolling updates | Rollout completes after the client disconnects | 🟠 UNVERIFIED | none |
| FT-010 | liveness | Container runtime and images | Failed start is retried in place with backoff | 🟠 UNVERIFIED | none |
| FT-011 | invariant | Container runtime and images | A bad image stays on its machine | 🟠 UNVERIFIED | none |
| FT-012 | invariant | Container runtime and images | Registry outage spares images already present | 🟠 UNVERIFIED | none |
| FT-013 | invariant | Container runtime and images | Runtime outage is never read as no containers | 🟠 UNVERIFIED | none |
| FT-014 | invariant | Container runtime and images | A stalled image pull never blocks its machine | 🟠 UNVERIFIED | none |
| FT-015 | invariant | Machine reconciliation | Quorum loss stops no running instance | 🟠 UNVERIFIED | none |
| FT-016 | liveness | Machine reconciliation | Exited container restarts without any voter | 🟠 UNVERIFIED | none |
| FT-017 | invariant | Machine reconciliation | Full disk on a member stops nothing | 🟠 UNVERIFIED | none |
| FT-018 | invariant | Failure handling and rescheduling | Reallocation waits for the committed unreachable delay | 🟠 UNVERIFIED | none |
| FT-019 | liveness | Failure handling and rescheduling | Stateless instances of a lost machine run elsewhere | 🟠 UNVERIFIED | none |
| FT-020 | invariant | Failure handling and rescheduling | A stateful ordinal never gets a second copy | 🟠 UNVERIFIED | none |
| FT-021 | liveness | Failure handling and rescheduling | Only forced removal frees a lost stateful ordinal | 🟠 UNVERIFIED | none |
| FT-022 | invariant | Failure handling and rescheduling | A partitioned copy is never a second owner | 🟠 UNVERIFIED | none |
| FT-023 | invariant | Failure handling and rescheduling | A leader wall-clock step triggers nothing | 🟠 UNVERIFIED | none |
| FT-024 | invariant | Service discovery | DNS answers from the cached view without voters | 🟠 UNVERIFIED | none |
| FT-025 | invariant | Network policy | Policy enforcement holds without voters | 🟠 UNVERIFIED | none |
| FT-026 | invariant | Ingress and routes | Routes keep answering without voters | 🟠 UNVERIFIED | none |
| FT-027 | invariant | Ingress and routes | Surviving ingress machine keeps serving routes | 🟠 UNVERIFIED | none |
| FT-028 | liveness | Ingress and routes | Route survives losing one backend machine | 🟠 UNVERIFIED | none |
| FT-029 | invariant | Jobs | Job attempt on an unreachable machine is unknown | 🟠 UNVERIFIED | none |
| FT-030 | invariant | Crons | No double fire under leader change and drift | 🟠 UNVERIFIED | none |
| FT-031 | liveness | Crons | Due occurrences survive leader change and drift | 🟠 UNVERIFIED | none |
| FT-032 | invariant | Crons | Forbid never overlaps a lost machine's run | 🟠 UNVERIFIED | none |
| FT-033 | liveness | Webhooks | Receiver outage delays events and loses none | 🟠 UNVERIFIED | none |
| FT-034 | liveness | Webhooks | A poison event never blocks later events | 🟠 UNVERIFIED | none |
| FT-035 | liveness | Machine autoscaling | Failed capacity request is reissued | 🟠 UNVERIFIED | none |
| FT-036 | use-case | Observability | Local status answers without a quorum | 🟠 UNVERIFIED | none |

### Recovery

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| REC-001 | invariant | Installation and daemon lifecycle | Daemon restart adopts containers and restarts none | 🟠 UNVERIFIED | none |
| REC-002 | invariant | Installation and daemon lifecycle | Binary replaced in place keeps workloads and state | 🟠 UNVERIFIED | none |
| REC-003 | liveness | Cluster bootstrap and enrolment | Crashed joiner completes its enrolment | 🟠 UNVERIFIED | none |
| REC-004 | liveness | Membership and failure detection | Healed machine becomes eligible again | 🟠 UNVERIFIED | none |
| REC-005 | invariant | Consensus and replicated state | No acknowledged write is lost | 🟠 UNVERIFIED | none |
| REC-006 | invariant | Consensus and replicated state | Crash mid-apply leaves an entry boundary | 🟠 UNVERIFIED | none |
| REC-007 | liveness | Consensus and replicated state | Lagging standby catches up within a minute | 🟠 UNVERIFIED | none |
| REC-008 | liveness | Machine management | Removed machine cleans up and stops on return | 🟠 UNVERIFIED | none |
| REC-009 | liveness | Machine management | Drain resumes after a daemon restart | 🟠 UNVERIFIED | none |
| REC-010 | use-case | Machine management | Forced leave removes a never-joined record | 🟠 UNVERIFIED | none |
| REC-011 | liveness | Scheduling and placement | Pending instance runs once faults stop | 🟠 UNVERIFIED | none |
| REC-012 | liveness | Rolling updates | Rolling update resumes after a leader change | 🟠 UNVERIFIED | none |
| REC-013 | liveness | Container runtime and images | Runtime restart brings every instance back once | 🟠 UNVERIFIED | none |
| REC-014 | invariant | Machine reconciliation | Crash between start and record leaves no duplicate | 🟠 UNVERIFIED | none |
| REC-015 | liveness | Machine reconciliation | Reboot starts stateless instances from the cache | 🟠 UNVERIFIED | none |
| REC-016 | invariant | Machine reconciliation | Stateful starts only after a voter confirms | 🟠 UNVERIFIED | none |
| REC-017 | liveness | Machine reconciliation | View digest mismatch heals with a full view | 🟠 UNVERIFIED | none |
| REC-018 | liveness | Failure handling and rescheduling | Stale copy is removed after a partition heals | 🟠 UNVERIFIED | none |
| REC-019 | liveness | Ingress and routes | Lost ingress proxy is reconfigured and serves | 🟠 UNVERIFIED | none |
| REC-020 | invariant | Storage and volumes | Volume data survives restarts on its home machine | 🟠 UNVERIFIED | none |
| REC-021 | liveness | Crons | Recorded occurrence starts once after leader crash | 🟠 UNVERIFIED | none |
| REC-022 | invariant | Crons | Catch-up runs at most one missed occurrence | 🟠 UNVERIFIED | none |
| REC-023 | invariant | Events | Event watch resumes without a gap | 🟠 UNVERIFIED | none |
| REC-024 | liveness | Webhooks | Webhook resends after a crash before cursor commit | 🟠 UNVERIFIED | none |
| REC-025 | liveness | Webhooks | Daemon webhook resumes after its daemon restarts | 🟠 UNVERIFIED | none |
| REC-026 | use-case | Backup and restore | Backup then restore reproduces control state | 🟠 UNVERIFIED | none |
| REC-027 | liveness | Backup and restore | Restore after quorum loss runs workloads again | 🟠 UNVERIFIED | none |
| REC-028 | invariant | Backup and restore | Restored cluster fences remnants of the old one | 🟠 UNVERIFIED | none |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| SEC-001 | invariant | Installation and daemon lifecycle | Host exposes only documented ports | 🟠 UNVERIFIED | none |
| SEC-002 | invariant | Cluster bootstrap and enrolment | No enrolment without a valid join token | 🟠 UNVERIFIED | none |
| SEC-003 | invariant | Cluster bootstrap and enrolment | Revoked join token rejects retries | 🟠 UNVERIFIED | none |
| SEC-004 | invariant | Cluster bootstrap and enrolment | Joiner pins the cluster CA fingerprint | 🟠 UNVERIFIED | none |
| SEC-005 | invariant | Cluster bootstrap and enrolment | Cluster keys reach only recorded machines | 🟠 UNVERIFIED | none |
| SEC-006 | invariant | Membership and failure detection | Forged or replayed gossip changes nothing | 🟠 UNVERIFIED | none |
| SEC-007 | invariant | Admin API | Cluster port speaks only TLS 1.2 or later | 🟠 UNVERIFIED | none |
| SEC-008 | invariant | Admin API | Unauthenticated floods never starve consensus | 🟠 UNVERIFIED | none |
| SEC-009 | invariant | Admin API | Idempotency keys never cross tokens | 🟠 UNVERIFIED | none |
| SEC-010 | invariant | CLI | Remote CLI verifies the cluster CA | 🟠 UNVERIFIED | none |
| SEC-011 | invariant | Container runtime and images | Pod containers get no host privileges | 🟠 UNVERIFIED | none |
| SEC-012 | invariant | Container runtime and images | Pod process count is capped | 🟠 UNVERIFIED | none |
| SEC-013 | invariant | Pod networking | Pod traffic origin cannot be forged | 🟠 UNVERIFIED | none |
| SEC-014 | invariant | Pod networking | Pods cannot reach host-local services | 🟠 UNVERIFIED | none |
| SEC-015 | invariant | Pod networking | Pods cannot inject into overlay ports | 🟠 UNVERIFIED | none |
| SEC-016 | invariant | Network policy | Cross-app traffic denied without a Connection | 🟠 UNVERIFIED | none |
| SEC-017 | invariant | Network policy | Reused pod address inherits no old allow rule | 🟠 UNVERIFIED | none |
| SEC-018 | liveness | Network policy | Deleted Connection stops its traffic within 5 s | 🟠 UNVERIFIED | none |
| SEC-019 | invariant | Network policy | Policy changes never admit a denied flow | 🟠 UNVERIFIED | none |
| SEC-020 | invariant | Network policy | Foreign host firewall rules left intact | 🟠 UNVERIFIED | none |
| SEC-021 | invariant | Storage and volumes | Hostpath volumes confined to safe host paths | 🟠 UNVERIFIED | none |
| SEC-022 | invariant | Secrets | Secret values never pass through arguments | 🟠 UNVERIFIED | none |
| SEC-023 | use-case | Secrets | Deleting a secret removes its value | 🟠 UNVERIFIED | none |
| SEC-024 | use-case | Secrets | Secret reaches containers as named variable | 🟠 UNVERIFIED | none |
| SEC-025 | use-case | Secrets | Rotation rolls out every referencing pod | 🟠 UNVERIFIED | none |
| SEC-026 | invariant | Secrets | No plaintext credentials at rest | 🟠 UNVERIFIED | none |
| SEC-027 | invariant | Secrets | No secret value in any output | 🟠 UNVERIFIED | none |
| SEC-028 | invariant | Authentication and authorization | Requests without a valid token are refused | 🟠 UNVERIFIED | none |
| SEC-029 | liveness | Authentication and authorization | Token revocation applies within 5 s | 🟠 UNVERIFIED | none |
| SEC-030 | liveness | Authentication and authorization | Role changes apply within 5 s | 🟠 UNVERIFIED | none |
| SEC-031 | invariant | Authentication and authorization | Join token refused outside enrolment | 🟠 UNVERIFIED | none |
| SEC-032 | invariant | Authentication and authorization | Token secret shown once and stored hashed | 🟠 UNVERIFIED | none |
| SEC-033 | invariant | Authentication and authorization | Read role cannot change state | 🟠 UNVERIFIED | none |
| SEC-034 | use-case | Authentication and authorization | Custom roles grant only listed permissions | 🟠 UNVERIFIED | none |
| SEC-035 | invariant | Authentication and authorization | Local socket restricted to root | 🟠 UNVERIFIED | none |
| SEC-036 | invariant | Authentication and authorization | Peer API admits only cluster certificates | 🟠 UNVERIFIED | none |
| SEC-037 | use-case | Authentication and authorization | Issued certificates pass strict X.509 verification | 🟠 UNVERIFIED | none |
| SEC-038 | invariant | Authentication and authorization | Cluster certificates never lapse in service | 🟠 UNVERIFIED | none |
| SEC-039 | invariant | Webhooks | Webhook deliveries are signed and verifiable | 🟠 UNVERIFIED | none |
| SEC-040 | invariant | Webhooks | Webhook URLs cannot target daemon endpoints | 🟠 UNVERIFIED | none |
| SEC-041 | invariant | Backup and restore | Backup is admin-only and created 0600 | 🟠 UNVERIFIED | none |
| SEC-042 | invariant | Observability | Security actions leave an audit trail | 🟠 UNVERIFIED | none |
| SEC-043 | invariant | Observability | Repeated authentication failures are reported | 🟠 UNVERIFIED | none |

### Resource management

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| RES-001 | invariant | Installation and daemon lifecycle | Daemon footprint does not grow under churn | 🟠 UNVERIFIED | none |
| RES-002 | invariant | Consensus and replicated state | Replicated log compacted so voter disk stays bounded | 🟠 UNVERIFIED | none |
| RES-003 | invariant | Machine management | Allocatable equals capacity minus fixed reservation | 🟠 UNVERIFIED | none |
| RES-004 | invariant | Machine management | Leave and uninstall leave no network residue | 🟠 UNVERIFIED | none |
| RES-005 | invariant | Admin API | Idempotency keys expire after 24 hours | 🟠 UNVERIFIED | none |
| RES-006 | invariant | App and pod lifecycle | No leaked reservation after any release path | 🟠 UNVERIFIED | none |
| RES-007 | liveness | App and pod lifecycle | App delete leaves no network or volume orphans | 🟠 UNVERIFIED | none |
| RES-008 | invariant | App and pod lifecycle | App quota is never exceeded | 🟠 UNVERIFIED | none |
| RES-009 | invariant | Scheduling and placement | Reservations never exceed allocatable even from stale leaders | 🟠 UNVERIFIED | none |
| RES-010 | invariant | Scheduling and placement | CPU requests rounded up to whole millicores | 🟠 UNVERIFIED | none |
| RES-011 | invariant | Scheduling and placement | Exactly one capacity event per shortage | 🟠 UNVERIFIED | none |
| RES-012 | use-case | Container runtime and images | Memory limit enforced and kill reported | 🟠 UNVERIFIED | none |
| RES-013 | use-case | Container runtime and images | CPU use throttled to its limit | 🟠 UNVERIFIED | none |
| RES-014 | invariant | Container runtime and images | Unused images and stopped containers are collected | 🟠 UNVERIFIED | none |
| RES-015 | invariant | Container runtime and images | Container log storage is capped per container | 🟠 UNVERIFIED | none |
| RES-016 | invariant | Machine reconciliation | No physical overcommit from stale copies on rejoin | 🟠 UNVERIFIED | none |
| RES-017 | invariant | Pod networking | Address blocks and instance addresses never collide | 🟠 UNVERIFIED | none |
| RES-018 | invariant | Storage and volumes | Retained volumes stay listed until deleted | 🟠 UNVERIFIED | none |
| RES-019 | invariant | Jobs | Job run logs bounded in size and age | 🟠 UNVERIFIED | none |
| RES-020 | invariant | Events | Event log trimmed never past webhook cursors | 🟠 UNVERIFIED | none |
| RES-021 | invariant | Machine autoscaling | Capacity requests cover each shortage at most once | 🟠 UNVERIFIED | none |
| RES-022 | invariant | Machine autoscaling | Scale-down never terminates busy machines or voters | 🟠 UNVERIFIED | none |
| RES-023 | invariant | Machine autoscaling | Expansion never exceeds max_machines | 🟠 UNVERIFIED | none |

### Scalability

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| SCA-001 | invariant | Membership and failure detection | Membership traffic per probe bounded at any size | 🟠 UNVERIFIED | none |
| SCA-002 | liveness | Membership and failure detection | Crash detected everywhere within logarithmic periods | 🟠 UNVERIFIED | none |
| SCA-003 | invariant | Membership and failure detection | No false removal at 2000 members under loss | 🟠 UNVERIFIED | none |
| SCA-004 | invariant | Membership and failure detection | Join member-list pull bounded | 🟠 UNVERIFIED | none |
| SCA-005 | invariant | Consensus and replicated state | Plain members hold no replicated log | 🟠 UNVERIFIED | none |
| SCA-006 | invariant | Consensus and replicated state | State store and backup grow linearly | 🟠 UNVERIFIED | none |
| SCA-007 | use-case | Admin API | Admin API p99 under 1 s at size | 🟠 UNVERIFIED | none |
| SCA-008 | invariant | Admin API | Lists paginate at size without gaps or repeats | 🟠 UNVERIFIED | none |
| SCA-009 | invariant | Blueprint management | Small-change commit latency independent of totals | 🟠 UNVERIFIED | none |
| SCA-010 | liveness | Scheduling and placement | 5000 instances placed within 60 s | 🟠 UNVERIFIED | none |
| SCA-011 | invariant | Scheduling and placement | Scheduler and capacity passes linear in size | 🟠 UNVERIFIED | none |
| SCA-012 | invariant | Scheduling and placement | No invariant broken at size under churn | 🟠 UNVERIFIED | none |
| SCA-013 | liveness | Machine reconciliation | Observed state converges within 60 s at size | 🟠 UNVERIFIED | none |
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
| EDGE-001 | use-case | Cluster bootstrap and enrolment | One-machine cluster needs no second machine | 🟠 UNVERIFIED | none |
| EDGE-002 | use-case | Cluster bootstrap and enrolment | Two-machine cluster uses both machines | 🟠 UNVERIFIED | none |
| EDGE-003 | invariant | Cluster bootstrap and enrolment | Init or join on enrolled machine refused | 🟠 UNVERIFIED | none |
| EDGE-004 | invariant | Cluster bootstrap and enrolment | Exhausted pod CIDR refuses new joins | 🟠 UNVERIFIED | none |
| EDGE-005 | invariant | Machine management | Leaving the only voter refused | 🟠 UNVERIFIED | none |
| EDGE-006 | use-case | Machine management | Leaving the machine serving the request | 🟠 UNVERIFIED | none |
| EDGE-007 | use-case | Machine management | Cordoning every machine | 🟠 UNVERIFIED | none |
| EDGE-008 | invariant | Admin API | Out-of-range pagination parameters handled | 🟠 UNVERIFIED | none |
| EDGE-009 | use-case | Admin API | page_token wins over cursor | 🟠 UNVERIFIED | none |
| EDGE-010 | invariant | Blueprint management | Malformed blueprint rejected whole | 🟠 UNVERIFIED | none |
| EDGE-011 | invariant | Blueprint management | Names outside allowed alphabet or length refused | 🟠 UNVERIFIED | none |
| EDGE-012 | invariant | Blueprint management | Dangling references and dependency cycles refused | 🟠 UNVERIFIED | none |
| EDGE-013 | invariant | Blueprint management | Conflicting declarations refused | 🟠 UNVERIFIED | none |
| EDGE-014 | invariant | Blueprint management | Size limits enforced at the boundary | 🟠 UNVERIFIED | none |
| EDGE-015 | use-case | Blueprint management | Empty blueprint and empty lists accepted | 🟠 UNVERIFIED | none |
| EDGE-016 | invariant | Blueprint management | Deleting a referenced resource refused | 🟠 UNVERIFIED | none |
| EDGE-017 | use-case | Blueprint management | Rollback to a missing revision | 🟠 UNVERIFIED | none |
| EDGE-018 | use-case | App and pod lifecycle | Zero replicas and back | 🟠 UNVERIFIED | none |
| EDGE-019 | use-case | App and pod lifecycle | Deleting an app with running jobs | 🟠 UNVERIFIED | none |
| EDGE-020 | use-case | Scheduling and placement | Pod larger than every machine accepted | 🟠 UNVERIFIED | none |
| EDGE-021 | use-case | Scheduling and placement | More distinct replicas than machines | 🟠 UNVERIFIED | none |
| EDGE-022 | invariant | Scheduling and placement | Machine without free pod address ineligible | 🟠 UNVERIFIED | none |
| EDGE-023 | use-case | Health checks and lifecycle hooks | Single-retry check with long timeout | 🟠 UNVERIFIED | none |
| EDGE-024 | use-case | Storage and volumes | Unsatisfiable volume resize refused | 🟠 UNVERIFIED | none |
| EDGE-025 | use-case | Authentication and authorization | Token with zero uses or past expiry refused | 🟠 UNVERIFIED | none |
| EDGE-026 | use-case | Jobs | Job with retries 0 runs one attempt | 🟠 UNVERIFIED | none |
| EDGE-027 | use-case | Jobs | Job without timeout is never stopped | 🟠 UNVERIFIED | none |
| EDGE-028 | use-case | Crons | Calendar edge schedules fire exactly once | 🟠 UNVERIFIED | none |
| EDGE-029 | use-case | Pod autoscaling | Manual scale of an autoscaled pod is clamped | 🟠 UNVERIFIED | none |
| EDGE-030 | invariant | Backup and restore | Restore onto existing state refused | 🟠 UNVERIFIED | none |
| EDGE-031 | invariant | Backup and restore | Restore from a damaged backup refused | 🟠 UNVERIFIED | none |
| EDGE-032 | use-case | Observability | Very long log lines delivered intact | 🟠 UNVERIFIED | none |

## 5. Failed guarantees

None recorded: no review has been run.

## 6. Unverified guarantees

| ID | Name | Reason | Missing evidence |
|---|---|---|---|
| all 384 | every guarantee in section 4 | No review has been run since the rubrics were written | Everything each record's `pass_criteria` requires |

## 7. Acceptance

| Requirement | Satisfied |
|---|---|
| Every rubric has been evaluated | NO |
| Every guarantee has passed | NO |
| All mandatory evidence exists | NO |
| All evidence matches the reviewed commit and rubric versions | NO |

**Final verdict:** NOT ACCEPTED
