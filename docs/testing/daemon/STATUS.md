# Correctness Review: daemon and CLI (`nca`)

| Metadata | Value |
| --- | --- |
| Repository | nabedra/container-apps |
| Commit | d17420f424efe5dc2f2fa6a01ee19994b7a1a2af + December 7 laptop follow-up evidence (working tree) |
| Branch | review/system-code-performance |
| Review | Code and performance |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🕓 PENDING | ⛔ BLOCKED | 🟡 PARTIAL_PASS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| **384** | **29** | **36** | **0** | **34** | **285** |

Evidence reviewed for 384 of 384 guarantees.
By type: 158 use-case, 182 invariant, 44 liveness.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cluster bootstrap and enrolment | 17 | 2 | 1 | 0 | 0 | 14 |
| Machine management | 20 | 0 | 2 | 0 | 9 | 9 |
| Admin API | 22 | 1 | 2 | 0 | 1 | 18 |
| Blueprint management | 19 | 1 | 4 | 0 | 1 | 13 |
| App and pod lifecycle | 20 | 2 | 6 | 0 | 0 | 12 |
| Scheduling and placement | 21 | 0 | 1 | 0 | 2 | 18 |
| Rolling updates | 9 | 1 | 1 | 0 | 0 | 7 |
| Machine reconciliation | 20 | 0 | 0 | 0 | 1 | 19 |
| Secrets | 8 | 0 | 1 | 0 | 0 | 7 |
| Crons | 15 | 2 | 1 | 0 | 0 | 12 |
| Webhooks | 14 | 4 | 0 | 0 | 0 | 10 |
| Membership and failure detection | 10 | 0 | 3 | 0 | 0 | 7 |
| Consensus and replicated state | 27 | 0 | 1 | 0 | 1 | 25 |
| Installation and daemon lifecycle | 16 | 2 | 0 | 0 | 1 | 13 |
| CLI | 4 | 0 | 0 | 0 | 1 | 3 |
| Health checks and lifecycle hooks | 6 | 1 | 2 | 0 | 0 | 3 |
| Container runtime and images | 18 | 2 | 1 | 0 | 2 | 13 |
| Pod networking | 10 | 0 | 0 | 0 | 4 | 6 |
| Service discovery | 5 | 0 | 1 | 0 | 1 | 3 |
| Network policy | 8 | 0 | 0 | 0 | 5 | 3 |
| Ingress and routes | 12 | 2 | 0 | 0 | 1 | 9 |
| Storage and volumes | 11 | 0 | 3 | 0 | 0 | 8 |
| Jobs | 10 | 1 | 1 | 0 | 0 | 8 |
| Events | 9 | 4 | 0 | 0 | 0 | 5 |
| Pod autoscaling | 5 | 2 | 0 | 0 | 0 | 3 |
| Machine autoscaling | 10 | 0 | 1 | 0 | 1 | 8 |
| Cells | 3 | 0 | 0 | 0 | 1 | 2 |
| Backup and restore | 8 | 0 | 0 | 0 | 2 | 6 |
| Observability | 7 | 0 | 3 | 0 | 0 | 4 |
| Authentication and authorization | 12 | 2 | 1 | 0 | 0 | 9 |
| Failure handling and rescheduling | 8 | 0 | 0 | 0 | 0 | 8 |
| **Total** | **384** | **29** | **36** | **0** | **34** | **285** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Concurrency](rubrics/concurrency.csv) | 21 | 2 | 3 | 0 | 1 | 15 |
| [Coordination](rubrics/coordination.csv) | 19 | 0 | 0 | 0 | 0 | 19 |
| [Correctness](rubrics/correctness.csv) | 127 | 8 | 5 | 0 | 15 | 99 |
| [Edge cases](rubrics/edge_cases.csv) | 32 | 3 | 9 | 0 | 4 | 16 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 36 | 3 | 3 | 0 | 2 | 28 |
| [Idempotency](rubrics/idempotency.csv) | 14 | 0 | 1 | 0 | 0 | 13 |
| [Performance](rubrics/performance.csv) | 24 | 9 | 4 | 0 | 2 | 9 |
| [Recovery](rubrics/recovery.csv) | 28 | 2 | 0 | 0 | 1 | 25 |
| [Resource management](rubrics/resource_management.csv) | 23 | 1 | 5 | 0 | 1 | 16 |
| [Scalability](rubrics/scalability.csv) | 17 | 0 | 4 | 0 | 0 | 13 |
| [Security](rubrics/security.csv) | 43 | 1 | 2 | 0 | 8 | 32 |
| **Total** | **384** | **29** | **36** | **0** | **34** | **285** |

## 4. Guarantee triage

The status labels below classify the former UNVERIFIED rows. They are triage dispositions, not final rubric verdicts: PARTIAL_PASS records a positive subset only, BLOCKED records an inconclusive or obstructed full check, and PENDING means no attempt is recorded. PASS and FAIL remain the existing evidence-backed rubric verdicts. The original observation, current verdict, and trace remain in the [execution ledger](../EXECUTION-LEDGER.csv); each triaged row is also listed in the [unverified triage catalog](../UNVERIFIED-TRIAGE.csv).


Historical design evidence remains linked where implementation evidence is pending. Evidence for a guarantee is stored under its rubric category.

### Concurrency

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| CON-001 | invariant | Cluster bootstrap and enrolment | Concurrent joins never exceed token uses | 🟢 PASS | [Code and performance review](evidence/concurrency/CON-001.md#code-and-performance-review) |
| CON-002 | invariant | Machine management | A leave never removes a machine holding allocations | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-002.md#code-and-performance-review) |
| CON-003 | liveness | Machine management | Concurrent drains finish without placing on drained machines | ⛔ BLOCKED | [Code and performance review](evidence/concurrency/CON-003.md#code-and-performance-review) |
| CON-004 | invariant | Admin API | One winner among If-Match writes to a resource | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-004.md#code-and-performance-review) |
| CON-005 | invariant | Admin API | Same-name creates leave exactly one resource | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-005.md#code-and-performance-review) |
| CON-006 | invariant | Blueprint management | One revision-advancing conditional blueprint write per expected revision | 🟢 PASS | [Code and performance review](evidence/concurrency/CON-006.md#code-and-performance-review) |
| CON-007 | invariant | Blueprint management | An apply racing a scale never mixes writes | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-007.md#code-and-performance-review) |
| CON-008 | invariant | App and pod lifecycle | Concurrent scales settle on the last commit | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-008.md#code-and-performance-review) |
| CON-009 | invariant | App and pod lifecycle | Nothing of a deleted pod survives racing changes | 🔴 FAIL | [Code and performance review](evidence/concurrency/CON-009.md#code-and-performance-review) |
| CON-010 | invariant | Scheduling and placement | Stale placements never land on ineligible machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-010.md#code-and-performance-review) |
| CON-011 | invariant | Scheduling and placement | Isolation holds under concurrent placements | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-011.md#code-and-performance-review) |
| CON-012 | invariant | Scheduling and placement | Late or repeated placements never add an owner | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-012.md#code-and-performance-review) |
| CON-013 | invariant | Rolling updates | Only the current generation starts at its digest | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-013.md#code-and-performance-review) |
| CON-014 | invariant | Rolling updates | One surge at most when scales race rollouts | 🔴 FAIL | [Code and performance review](evidence/concurrency/CON-014.md#code-and-performance-review) |
| CON-015 | invariant | Rolling updates | A stateful ordinal never has two copies | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-015.md#code-and-performance-review) |
| CON-016 | invariant | Machine reconciliation | Late or reordered view deltas never revive releases | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-016.md#code-and-performance-review) |
| CON-017 | invariant | Machine reconciliation | Stale status reports never touch the current allocation | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-017.md#code-and-performance-review) |
| CON-018 | invariant | Secrets | One secret version per pod generation | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-018.md#code-and-performance-review) |
| CON-019 | invariant | Secrets | Concurrent rotations: the last commit wins | 🔴 FAIL | [Code and performance review](evidence/concurrency/CON-019.md#code-and-performance-review) |
| CON-020 | invariant | Crons | Two leaders record one run per occurrence | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-020.md#code-and-performance-review) |
| CON-021 | invariant | Webhooks | Two delivering leaders never move a cursor back | 🟡 PARTIAL_PASS | [Code and performance review](evidence/concurrency/CON-021.md#code-and-performance-review) |

### Coordination

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| COO-001 | liveness | Membership and failure detection | Joins and leaves reach every live member | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-001.md#code-and-performance-review) |
| COO-002 | invariant | Membership and failure detection | SWIM verdicts never change committed machine records | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-002.md#code-and-performance-review) |
| COO-003 | invariant | Consensus and replicated state | At most one leader per term | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-003.md#code-and-performance-review) |
| COO-004 | invariant | Consensus and replicated state | Acknowledged writes are linearizable | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-004.md#code-and-performance-review) |
| COO-005 | invariant | Consensus and replicated state | Reads through an endpoint see writes made there | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-005.md#code-and-performance-review) |
| COO-006 | use-case | Consensus and replicated state | Writes sent to any machine reach the leader | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-006.md#code-and-performance-review) |
| COO-007 | invariant | Consensus and replicated state | Voters hold identical state at equal positions | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-007.md#code-and-performance-review) |
| COO-008 | invariant | Consensus and replicated state | Batched commands are judged one by one | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-008.md#code-and-performance-review) |
| COO-009 | invariant | Consensus and replicated state | A storage fault fails the whole entry | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-009.md#code-and-performance-review) |
| COO-010 | invariant | Consensus and replicated state | Heartbeats never wait behind bulk traffic | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-010.md#code-and-performance-review) |
| COO-011 | invariant | Consensus and replicated state | Member view matches committed state at its position | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-011.md#code-and-performance-review) |
| COO-012 | invariant | Consensus and replicated state | Voter set shape is fixed | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-012.md#code-and-performance-review) |
| COO-013 | invariant | Consensus and replicated state | Standby promoted only when caught up | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-013.md#code-and-performance-review) |
| COO-014 | liveness | Consensus and replicated state | A leaving voter is replaced by a standby | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-014.md#code-and-performance-review) |
| COO-015 | invariant | Consensus and replicated state | Voter set changes only by operator command | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-015.md#code-and-performance-review) |
| COO-016 | invariant | Consensus and replicated state | Quorum preserved at every voter change | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-016.md#code-and-performance-review) |
| COO-017 | invariant | Consensus and replicated state | Removed voter answers unavailable and never gone | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-017.md#code-and-performance-review) |
| COO-018 | invariant | Consensus and replicated state | Removed voter has no effect on consensus | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-018.md#code-and-performance-review) |
| COO-019 | use-case | Machine management | No operation needs the init machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/coordination/COO-019.md#code-and-performance-review) |

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| COR-001 | use-case | Installation and daemon lifecycle | Install on a host with only Docker | 🟢 PASS | [Code and performance review](evidence/correctness/COR-001.md#code-and-performance-review) |
| COR-002 | use-case | Installation and daemon lifecycle | Uninstall removes the unit and keeps data | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-002.md#code-and-performance-review) |
| COR-003 | use-case | Installation and daemon lifecycle | Daemon control commands spare workloads | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-003.md#code-and-performance-review) |
| COR-004 | use-case | Installation and daemon lifecycle | Missing host prerequisites are refused by name | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-004.md#code-and-performance-review) |
| COR-005 | invariant | Installation and daemon lifecycle | Daemon never needs Python at runtime | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-005.md#code-and-performance-review) |
| COR-006 | invariant | Installation and daemon lifecycle | No cloud provider dependency at runtime | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-006.md#code-and-performance-review) |
| COR-007 | use-case | Cluster bootstrap and enrolment | Init creates a one-voter cluster | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-007.md#code-and-performance-review) |
| COR-008 | use-case | Cluster bootstrap and enrolment | Init assigns a block from the pod CIDR | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-008.md#code-and-performance-review) |
| COR-009 | use-case | Cluster bootstrap and enrolment | Init machine serves routes as ingress | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-009.md#code-and-performance-review) |
| COR-010 | use-case | Cluster bootstrap and enrolment | Join enrols a machine through any member | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-010.md#code-and-performance-review) |
| COR-011 | use-case | Cluster bootstrap and enrolment | Three enrolled machines show three voters | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-011.md#code-and-performance-review) |
| COR-012 | use-case | Machine management | Machine list and get report inventory | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-012.md#code-and-performance-review) |
| COR-013 | use-case | Machine management | Label sets one machine label | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-013.md#code-and-performance-review) |
| COR-014 | use-case | Machine management | Label change never moves running instances | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-014.md#code-and-performance-review) |
| COR-015 | use-case | Machine management | Cordon blocks new placements only | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-015.md#code-and-performance-review) |
| COR-016 | use-case | Machine management | Drain moves every stateless instance off | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-016.md#code-and-performance-review) |
| COR-017 | use-case | Machine management | Drain keeps an instance bound to its volume | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-017.md#code-and-performance-review) |
| COR-018 | use-case | Machine management | Leave removes a machine for good | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-018.md#code-and-performance-review) |
| COR-019 | liveness | Machine management | Drain and leave finish despite a running job | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-019.md#code-and-performance-review) |
| COR-020 | use-case | Admin API | Errors share one body and code set | 🟢 PASS | [Code and performance review](evidence/correctness/COR-020.md#code-and-performance-review) |
| COR-021 | use-case | Admin API | Lists page with limit and page_token | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-021.md#code-and-performance-review) |
| COR-022 | use-case | Admin API | ETag and If-Match guard each resource | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-022.md#code-and-performance-review) |
| COR-023 | use-case | Admin API | One blueprint JSON format round-trips | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-023.md#code-and-performance-review) |
| COR-024 | use-case | Admin API | Socket and TLS port serve one API | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-024.md#code-and-performance-review) |
| COR-025 | use-case | CLI | Every --json output is the API body | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-025.md#code-and-performance-review) |
| COR-026 | use-case | CLI | Exit status reports success or failure | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-026.md#code-and-performance-review) |
| COR-027 | use-case | CLI | Contexts select the target cluster | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-027.md#code-and-performance-review) |
| COR-028 | use-case | Blueprint management | Plan reports changes and changes nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-028.md#code-and-performance-review) |
| COR-029 | use-case | Blueprint management | Apply commits exactly one new revision | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-029.md#code-and-performance-review) |
| COR-030 | use-case | Blueprint management | Rollback commits old content as new revision | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-030.md#code-and-performance-review) |
| COR-031 | invariant | Blueprint management | Blueprint history is append-only | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-031.md#code-and-performance-review) |
| COR-032 | invariant | Blueprint management | Nothing is pruned without the flag | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-032.md#code-and-performance-review) |
| COR-033 | invariant | Blueprint management | Prune never deletes a retained volume | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-033.md#code-and-performance-review) |
| COR-034 | use-case | App and pod lifecycle | Two-pod app runs on three machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-034.md#code-and-performance-review) |
| COR-035 | use-case | App and pod lifecycle | Stop keeps the spec, start restores it | 🔴 FAIL | [Code and performance review](evidence/correctness/COR-035.md#code-and-performance-review) |
| COR-036 | use-case | App and pod lifecycle | Restart replaces every instance once | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-036.md#code-and-performance-review) |
| COR-037 | use-case | App and pod lifecycle | Delete removes every container of the target | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-037.md#code-and-performance-review) |
| COR-038 | use-case | App and pod lifecycle | Scale keeps ordinals contiguous and stable | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-038.md#code-and-performance-review) |
| COR-039 | use-case | App and pod lifecycle | Pod rollback restores an earlier pod spec | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-039.md#code-and-performance-review) |
| COR-040 | use-case | App and pod lifecycle | Instance states follow one documented sequence | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-040.md#code-and-performance-review) |
| COR-041 | use-case | App and pod lifecycle | Container receives declared command, args and env | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-041.md#code-and-performance-review) |
| COR-042 | invariant | App and pod lifecycle | Dependent pod starts after its dependency | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-042.md#code-and-performance-review) |
| COR-043 | invariant | App and pod lifecycle | Pod generation numbers are never reused | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-043.md#code-and-performance-review) |
| COR-044 | use-case | Scheduling and placement | Placement honours every requested resource | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-044.md#code-and-performance-review) |
| COR-045 | use-case | Scheduling and placement | Pack and spread distribute replicas | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-045.md#code-and-performance-review) |
| COR-046 | invariant | Scheduling and placement | Isolation level holds on every machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-046.md#code-and-performance-review) |
| COR-047 | invariant | Scheduling and placement | Selectors and cells restrict eligible machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-047.md#code-and-performance-review) |
| COR-048 | invariant | Scheduling and placement | Distinct machines never co-locate replicas | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-048.md#code-and-performance-review) |
| COR-049 | use-case | Scheduling and placement | Most constrained pods are placed first | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-049.md#code-and-performance-review) |
| COR-050 | use-case | Scheduling and placement | Unschedulable instance stays pending with reason | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-050.md#code-and-performance-review) |
| COR-051 | use-case | Rolling updates | Stateless update surges by one | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-051.md#code-and-performance-review) |
| COR-052 | use-case | Rolling updates | Stateful update replaces one ordinal at a time | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-052.md#code-and-performance-review) |
| COR-053 | invariant | Rolling updates | Failing new generation keeps old serving | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-053.md#code-and-performance-review) |
| COR-054 | use-case | Health checks and lifecycle hooks | Readiness check sets the Ready status | 🔴 FAIL | [Code and performance review](evidence/correctness/COR-054.md#code-and-performance-review) |
| COR-055 | use-case | Health checks and lifecycle hooks | Liveness failures restart the container | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-055.md#code-and-performance-review) |
| COR-056 | use-case | Health checks and lifecycle hooks | Startup check holds off other checks | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-056.md#code-and-performance-review) |
| COR-057 | use-case | Health checks and lifecycle hooks | Probe kinds decide pass and fail | 🟢 PASS | [Code and performance review](evidence/correctness/COR-057.md#code-and-performance-review) |
| COR-058 | use-case | Health checks and lifecycle hooks | Hooks run in order within their timers | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-058.md#code-and-performance-review) |
| COR-059 | invariant | Container runtime and images | Image tag pinned to one digest per generation | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-059.md#code-and-performance-review) |
| COR-060 | use-case | Container runtime and images | Image resolve reports the current digest | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-060.md#code-and-performance-review) |
| COR-061 | use-case | Container runtime and images | Private registry credentials authenticate pulls | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-061.md#code-and-performance-review) |
| COR-062 | use-case | Container runtime and images | Instance logs read and follow | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-062.md#code-and-performance-review) |
| COR-063 | use-case | Container runtime and images | Replaced container's last output stays readable | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-063.md#code-and-performance-review) |
| COR-064 | use-case | Container runtime and images | Exec runs a command in an instance | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-064.md#code-and-performance-review) |
| COR-065 | use-case | Machine reconciliation | Containers carry labels naming their allocation | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-065.md#code-and-performance-review) |
| COR-066 | invariant | Machine reconciliation | Machine starts only its listed allocations | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-066.md#code-and-performance-review) |
| COR-067 | invariant | Machine reconciliation | Containers without nca labels are untouched | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-067.md#code-and-performance-review) |
| COR-068 | liveness | Machine reconciliation | Missing or exited listed container runs again | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-068.md#code-and-performance-review) |
| COR-069 | liveness | Machine reconciliation | Unlisted labelled container is removed | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-069.md#code-and-performance-review) |
| COR-070 | use-case | Pod networking | Instance address comes from its machine's block | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-070.md#code-and-performance-review) |
| COR-071 | use-case | Pod networking | Pod traffic keeps its source address | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-071.md#code-and-performance-review) |
| COR-072 | use-case | Pod networking | Pods reach destinations outside the cluster | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-072.md#code-and-performance-review) |
| COR-073 | use-case | Pod networking | Overlay carries full-size packets | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-073.md#code-and-performance-review) |
| COR-074 | use-case | Service discovery | Service name answers exactly the ready instances | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-074.md#code-and-performance-review) |
| COR-075 | use-case | Service discovery | Ordinal name answers one instance regardless of readiness | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-075.md#code-and-performance-review) |
| COR-076 | use-case | Service discovery | Other names go to the host resolver | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-076.md#code-and-performance-review) |
| COR-077 | use-case | Network policy | Same-app traffic allowed on every port | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-077.md#code-and-performance-review) |
| COR-078 | use-case | Network policy | Connection opens the flow it names | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-078.md#code-and-performance-review) |
| COR-079 | use-case | Ingress and routes | Route serves its domain and path everywhere | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-079.md#code-and-performance-review) |
| COR-080 | use-case | Ingress and routes | HTTPS mode follows the route field | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-080.md#code-and-performance-review) |
| COR-081 | invariant | Ingress and routes | Ingress forwards only to ready instances | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-081.md#code-and-performance-review) |
| COR-082 | use-case | Ingress and routes | Rolling update serves with no failed request | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-082.md#code-and-performance-review) |
| COR-083 | use-case | Ingress and routes | Ingress passes the client address | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-083.md#code-and-performance-review) |
| COR-084 | use-case | Ingress and routes | WebSocket and streamed responses pass through | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-084.md#code-and-performance-review) |
| COR-085 | use-case | Storage and volumes | Persistent volume survives instance replacement | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-085.md#code-and-performance-review) |
| COR-086 | use-case | Storage and volumes | Ephemeral and memory volumes start empty | 🔴 FAIL | [Code and performance review](evidence/correctness/COR-086.md#code-and-performance-review) |
| COR-087 | use-case | Storage and volumes | Volume scope decides who shares data | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-087.md#code-and-performance-review) |
| COR-088 | use-case | Storage and volumes | Hostpath driver mounts an operator path | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-088.md#code-and-performance-review) |
| COR-089 | use-case | Storage and volumes | Mounts honour path and read_only | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-089.md#code-and-performance-review) |
| COR-090 | use-case | Storage and volumes | Retain decides whether data outlives deletion | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-090.md#code-and-performance-review) |
| COR-091 | use-case | Storage and volumes | Resize keeps data and running instances | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-091.md#code-and-performance-review) |
| COR-092 | use-case | Jobs | Job runs to completion | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-092.md#code-and-performance-review) |
| COR-093 | invariant | Jobs | Job attempts are distinct and bounded | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-093.md#code-and-performance-review) |
| COR-094 | use-case | Jobs | Timed out attempt is stopped and counted | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-094.md#code-and-performance-review) |
| COR-095 | use-case | Jobs | Cancel ends a run with no retry | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-095.md#code-and-performance-review) |
| COR-096 | use-case | Jobs | Run logs readable per attempt | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-096.md#code-and-performance-review) |
| COR-097 | use-case | Crons | Each occurrence fires once on time | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-097.md#code-and-performance-review) |
| COR-098 | use-case | Crons | Allow policy lets runs overlap | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-098.md#code-and-performance-review) |
| COR-099 | invariant | Crons | Forbid skips while a run is active | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-099.md#code-and-performance-review) |
| COR-100 | invariant | Crons | Replace stops the old run before starting | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-100.md#code-and-performance-review) |
| COR-101 | use-case | Crons | Manual run starts one run now | 🔴 FAIL | [Code and performance review](evidence/correctness/COR-101.md#code-and-performance-review) |
| COR-102 | invariant | Crons | Paused cron fires nothing and never backfills | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-102.md#code-and-performance-review) |
| COR-103 | use-case | Events | App pod and blueprint events follow causes | 🟢 PASS | [Code and performance review](evidence/correctness/COR-103.md#code-and-performance-review) |
| COR-104 | use-case | Events | Volume route job and capacity events follow causes | 🟢 PASS | [Code and performance review](evidence/correctness/COR-104.md#code-and-performance-review) |
| COR-105 | use-case | Events | Machine cell and daemon events follow causes | 🟢 PASS | [Code and performance review](evidence/correctness/COR-105.md#code-and-performance-review) |
| COR-106 | use-case | Events | Event list filters by type and cursor | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-106.md#code-and-performance-review) |
| COR-107 | invariant | Events | Event order is commit order everywhere | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-107.md#code-and-performance-review) |
| COR-108 | liveness | Events | Watch streams every new event | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-108.md#code-and-performance-review) |
| COR-109 | liveness | Webhooks | Subscribed events reach the receiver in order | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-109.md#code-and-performance-review) |
| COR-110 | use-case | Webhooks | Delivery follows the current subscription | 🟢 PASS | [PR1 evidence](evidence/correctness/COR-110.md#pr1-implementation-review) |
| COR-111 | use-case | Webhooks | Refused sends are retried with backoff | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-111.md#code-and-performance-review) |
| COR-112 | use-case | Webhooks | Test send makes one delivery | 🟢 PASS | [Code and performance review](evidence/correctness/COR-112.md#code-and-performance-review) |
| COR-113 | use-case | Webhooks | Daemon webhook delivers its machine's events | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-113.md#code-and-performance-review) |
| COR-114 | invariant | Pod autoscaling | Replicas stay within min and max | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-114.md#code-and-performance-review) |
| COR-115 | invariant | Pod autoscaling | At most one change per cooldown | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-115.md#code-and-performance-review) |
| COR-116 | use-case | Pod autoscaling | Scales toward the target of each metric | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-116.md#code-and-performance-review) |
| COR-117 | use-case | Machine autoscaling | Shortage issues a request with a join token | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-117.md#code-and-performance-review) |
| COR-118 | use-case | Machine autoscaling | Request states follow acknowledge fail and join | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-118.md#code-and-performance-review) |
| COR-119 | use-case | Machine autoscaling | Shrink asks only for an idle drained machine | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-119.md#code-and-performance-review) |
| COR-120 | use-case | Machine autoscaling | Paused policy issues no requests | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-120.md#code-and-performance-review) |
| COR-121 | use-case | Cells | Cell create list and delete | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-121.md#code-and-performance-review) |
| COR-122 | use-case | Cells | Cell status reports its machines and use | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-122.md#code-and-performance-review) |
| COR-123 | use-case | Cells | Cell drain empties every machine in it | ⛔ BLOCKED | [Code and performance review](evidence/correctness/COR-123.md#code-and-performance-review) |
| COR-124 | use-case | Backup and restore | Backup writes one consistent state copy | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-124.md#code-and-performance-review) |
| COR-125 | use-case | Observability | Cluster status reports leader and counts | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-125.md#code-and-performance-review) |
| COR-126 | use-case | Observability | Resource totals add up exactly | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/COR-126.md#code-and-performance-review) |
| COR-127 | use-case | Observability | Metrics report usage per instance | 🔴 FAIL | [Code and performance review](evidence/correctness/COR-127.md#code-and-performance-review) |

### Edge cases

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| EDGE-001 | use-case | Cluster bootstrap and enrolment | One-machine cluster needs no second machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-001.md#code-and-performance-review) |
| EDGE-002 | use-case | Cluster bootstrap and enrolment | Two-machine cluster uses both machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-002.md#code-and-performance-review) |
| EDGE-003 | invariant | Cluster bootstrap and enrolment | Init or join on enrolled machine refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-003.md#code-and-performance-review) |
| EDGE-004 | invariant | Cluster bootstrap and enrolment | Exhausted pod CIDR refuses new joins | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-004.md#code-and-performance-review) |
| EDGE-005 | invariant | Machine management | Leaving the only voter refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-005.md#code-and-performance-review) |
| EDGE-006 | use-case | Machine management | Leaving the machine serving the request | ⛔ BLOCKED | [Code and performance review](evidence/edge_cases/EDGE-006.md#code-and-performance-review) |
| EDGE-007 | use-case | Machine management | Cordoning every machine | ⛔ BLOCKED | [Code and performance review](evidence/edge_cases/EDGE-007.md#code-and-performance-review) |
| EDGE-008 | invariant | Admin API | Out-of-range pagination parameters handled | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-008.md#code-and-performance-review) |
| EDGE-009 | use-case | Admin API | page_token wins over cursor | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-009.md#code-and-performance-review) |
| EDGE-010 | invariant | Blueprint management | Malformed blueprint rejected whole | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-010.md#code-and-performance-review) |
| EDGE-011 | invariant | Blueprint management | Names outside allowed alphabet or length refused | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-011.md#code-and-performance-review) |
| EDGE-012 | invariant | Blueprint management | Dangling references and dependency cycles refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-012.md#code-and-performance-review) |
| EDGE-013 | invariant | Blueprint management | Conflicting declarations refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-013.md#code-and-performance-review) |
| EDGE-014 | invariant | Blueprint management | Size limits enforced at the boundary | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-014.md#code-and-performance-review) |
| EDGE-015 | use-case | Blueprint management | Empty blueprint and empty lists accepted | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-015.md#code-and-performance-review) |
| EDGE-016 | invariant | Blueprint management | Deleting a referenced resource refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-016.md#code-and-performance-review) |
| EDGE-017 | use-case | Blueprint management | Rollback to a missing revision | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-017.md#code-and-performance-review) |
| EDGE-018 | use-case | App and pod lifecycle | Zero replicas and back | 🟢 PASS | [Code and performance review](evidence/edge_cases/EDGE-018.md#code-and-performance-review) |
| EDGE-019 | use-case | App and pod lifecycle | Deleting an app with running jobs | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-019.md#code-and-performance-review) |
| EDGE-020 | use-case | Scheduling and placement | Pod larger than every machine accepted | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-020.md#code-and-performance-review) |
| EDGE-021 | use-case | Scheduling and placement | More distinct replicas than machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-021.md#code-and-performance-review) |
| EDGE-022 | invariant | Scheduling and placement | Machine without free pod address ineligible | ⛔ BLOCKED | [Code and performance review](evidence/edge_cases/EDGE-022.md#code-and-performance-review) |
| EDGE-023 | use-case | Health checks and lifecycle hooks | Single-retry check with long timeout | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-023.md#code-and-performance-review) |
| EDGE-024 | use-case | Storage and volumes | Unsatisfiable volume resize refused | 🔴 FAIL | [Code and performance review](evidence/edge_cases/EDGE-024.md#code-and-performance-review) |
| EDGE-025 | use-case | Authentication and authorization | Token with zero uses or past expiry refused | 🟢 PASS | [Code and performance review](evidence/edge_cases/EDGE-025.md#code-and-performance-review) |
| EDGE-026 | use-case | Jobs | Job with retries 0 runs one attempt | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-026.md#code-and-performance-review) |
| EDGE-027 | use-case | Jobs | Job without timeout is never stopped | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-027.md#code-and-performance-review) |
| EDGE-028 | use-case | Crons | Calendar edge schedules fire exactly once | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-028.md#code-and-performance-review) |
| EDGE-029 | use-case | Pod autoscaling | Manual scale of an autoscaled pod is clamped | 🟢 PASS | [Code and performance review](evidence/edge_cases/EDGE-029.md#code-and-performance-review) |
| EDGE-030 | invariant | Backup and restore | Restore onto existing state refused | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-030.md#code-and-performance-review) |
| EDGE-031 | invariant | Backup and restore | Restore from a damaged backup refused | ⛔ BLOCKED | [Code and performance review](evidence/edge_cases/EDGE-031.md#code-and-performance-review) |
| EDGE-032 | use-case | Observability | Very long log lines delivered intact | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/EDGE-032.md#code-and-performance-review) |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FT-001 | invariant | Installation and daemon lifecycle | SIGKILL of the daemon stops no container | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-001.md#code-and-performance-review) |
| FT-002 | liveness | Installation and daemon lifecycle | Daemon exits when its consensus core stops | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-002.md#code-and-performance-review) |
| FT-003 | liveness | Consensus and replicated state | New leader serves after the leader fails | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-003.md#code-and-performance-review) |
| FT-004 | invariant | Consensus and replicated state | Voter with a stopped core serves nothing | ⛔ BLOCKED | [Code and performance review](evidence/fault_tolerance/FT-004.md#code-and-performance-review) |
| FT-005 | invariant | Consensus and replicated state | Voter with a full disk acknowledges nothing unpersisted | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-005.md#code-and-performance-review) |
| FT-006 | invariant | Consensus and replicated state | Workloads on a voter never cost the leader | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-006.md#code-and-performance-review) |
| FT-007 | liveness | Admin API | Requests without a leader are answered in time | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-007.md#code-and-performance-review) |
| FT-008 | invariant | Admin API | Unavailable is never answered for a committed write | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-008.md#code-and-performance-review) |
| FT-009 | liveness | Rolling updates | Rollout completes after the client disconnects | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-009.md#code-and-performance-review) |
| FT-010 | liveness | Container runtime and images | Failed start is retried in place with backoff | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-010.md#code-and-performance-review) |
| FT-011 | invariant | Container runtime and images | A bad image stays on its machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-011.md#code-and-performance-review) |
| FT-012 | invariant | Container runtime and images | Registry outage spares images already present | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/FT-012.md#code-and-performance-review) |
| FT-013 | invariant | Container runtime and images | Runtime outage is never read as no containers | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/FT-013.md#code-and-performance-review) |
| FT-014 | invariant | Container runtime and images | A stalled image pull never blocks its machine | 🔴 FAIL | [Code and performance review](evidence/fault_tolerance/FT-014.md#code-and-performance-review) |
| FT-015 | invariant | Machine reconciliation | Quorum loss stops no running instance | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-015.md#code-and-performance-review) |
| FT-016 | liveness | Machine reconciliation | Exited container restarts without any voter | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-016.md#code-and-performance-review) |
| FT-017 | invariant | Machine reconciliation | Full disk on a member stops nothing | ⛔ BLOCKED | [Code and performance review](evidence/fault_tolerance/FT-017.md#code-and-performance-review) |
| FT-018 | invariant | Failure handling and rescheduling | Reallocation waits for the committed unreachable delay | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-018.md#code-and-performance-review) |
| FT-019 | liveness | Failure handling and rescheduling | Stateless instances of a lost machine run elsewhere | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-019.md#code-and-performance-review) |
| FT-020 | invariant | Failure handling and rescheduling | A stateful ordinal never gets a second copy | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-020.md#code-and-performance-review) |
| FT-021 | liveness | Failure handling and rescheduling | Only forced removal frees a lost stateful ordinal | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-021.md#code-and-performance-review) |
| FT-022 | invariant | Failure handling and rescheduling | A partitioned copy is never a second owner | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-022.md#code-and-performance-review) |
| FT-023 | invariant | Failure handling and rescheduling | A leader wall-clock step triggers nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-023.md#code-and-performance-review) |
| FT-024 | invariant | Service discovery | DNS answers from the cached view without voters | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-024.md#code-and-performance-review) |
| FT-025 | invariant | Network policy | Policy enforcement holds without voters | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-025.md#code-and-performance-review) |
| FT-026 | invariant | Ingress and routes | Routes keep answering without voters | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-026.md#code-and-performance-review) |
| FT-027 | invariant | Ingress and routes | Surviving ingress machine keeps serving routes | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-027.md#code-and-performance-review) |
| FT-028 | liveness | Ingress and routes | Route survives losing one backend machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-028.md#code-and-performance-review) |
| FT-029 | invariant | Jobs | Job attempt on an unreachable machine is unknown | 🔴 FAIL | [Code and performance review](evidence/fault_tolerance/FT-029.md#code-and-performance-review) |
| FT-030 | invariant | Crons | No double fire under leader change and drift | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-030.md#code-and-performance-review) |
| FT-031 | liveness | Crons | Due occurrences survive leader change and drift | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/FT-031.md#code-and-performance-review) |
| FT-032 | invariant | Crons | Forbid never overlaps a lost machine's run | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-032.md#code-and-performance-review) |
| FT-033 | liveness | Webhooks | Receiver outage delays events and loses none | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-033.md#code-and-performance-review) |
| FT-034 | liveness | Webhooks | A poison event never blocks later events | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-034.md#code-and-performance-review) |
| FT-035 | liveness | Machine autoscaling | Failed capacity request is reissued | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/FT-035.md#code-and-performance-review) |
| FT-036 | use-case | Observability | Local status answers without a quorum | 🔴 FAIL | [Code and performance review](evidence/fault_tolerance/FT-036.md#code-and-performance-review) |

### Idempotency

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| IDM-001 | use-case | Installation and daemon lifecycle | nca install run twice changes nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-001.md#code-and-performance-review) |
| IDM-002 | invariant | Cluster bootstrap and enrolment | Join retry keeps one identity and charge | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-002.md#code-and-performance-review) |
| IDM-003 | invariant | Machine management | Repeated machine state commands change nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-003.md#code-and-performance-review) |
| IDM-004 | invariant | Admin API | Same key and request replays stored response | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-004.md#code-and-performance-review) |
| IDM-005 | invariant | Admin API | Reused key with another request refused | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-005.md#code-and-performance-review) |
| IDM-006 | invariant | Admin API | Retry commits once across machines and failover | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-006.md#code-and-performance-review) |
| IDM-007 | invariant | Blueprint management | Identical apply adds no revision | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-007.md#code-and-performance-review) |
| IDM-008 | use-case | App and pod lifecycle | Scale to current replica count is a no-op | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-008.md#code-and-performance-review) |
| IDM-009 | invariant | Machine reconciliation | Reconcile over unchanged view does nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-009.md#code-and-performance-review) |
| IDM-010 | invariant | Machine reconciliation | Repeated status report changes nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-010.md#code-and-performance-review) |
| IDM-011 | invariant | Crons | Repeated pause or resume loses no occurrence | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-011.md#code-and-performance-review) |
| IDM-012 | invariant | Webhooks | Redelivered event keeps its event id | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-012.md#code-and-performance-review) |
| IDM-013 | invariant | Machine autoscaling | Repeated acknowledge or fail changes nothing | 🔴 FAIL | [Code and performance review](evidence/idempotency/IDM-013.md#code-and-performance-review) |
| IDM-014 | invariant | Machine autoscaling | Duplicate on_expand delivery yields one machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/idempotency/IDM-014.md#code-and-performance-review) |

### Performance

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PERF-001 | use-case | Installation and daemon lifecycle | Binary size and install footprint | 🟢 PASS | [Code and performance review](evidence/performance/PERF-001.md#code-and-performance-review) |
| PERF-002 | use-case | Installation and daemon lifecycle | Idle member memory and CPU versus agents | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-002.md#code-and-performance-review) |
| PERF-003 | use-case | Installation and daemon lifecycle | Idle voter memory and CPU versus servers | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-003.md#code-and-performance-review) |
| PERF-004 | use-case | Cluster bootstrap and enrolment | Time to init a cluster and join machines | 🟢 PASS | [Code and performance review](evidence/performance/PERF-004.md#code-and-performance-review) |
| PERF-005 | use-case | Membership and failure detection | Crash suspicion time versus Nomad and Swarm | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-005.md#code-and-performance-review) |
| PERF-006 | use-case | Membership and failure detection | Idle membership traffic per machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-006.md#code-and-performance-review) |
| PERF-007 | use-case | Consensus and replicated state | Leader failover gap seen by a client | 🔴 FAIL | [Code and performance review](evidence/performance/PERF-007.md#code-and-performance-review) |
| PERF-008 | use-case | Admin API | Admin API read and write latency | 🔴 FAIL | [Code and performance review](evidence/performance/PERF-008.md#code-and-performance-review) |
| PERF-009 | use-case | Admin API | Mixed mutation load on a small cluster | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-009.md#code-and-performance-review) |
| PERF-010 | use-case | Blueprint management | SDK apply round trip from a laptop | ⛔ BLOCKED | [Code and performance review](evidence/performance/PERF-010.md#code-and-performance-review) |
| PERF-011 | use-case | App and pod lifecycle | Pod startup latency with a cached image | 🔴 FAIL | [Code and performance review](evidence/performance/PERF-011.md#code-and-performance-review) |
| PERF-012 | use-case | App and pod lifecycle | Scale from 1 to 50 replicas | 🟢 PASS | [Code and performance review](evidence/performance/PERF-012.md#code-and-performance-review) |
| PERF-013 | use-case | Scheduling and placement | Placement throughput against the k3s scheduler | ⛔ BLOCKED | [Code and performance review](evidence/performance/PERF-013.md#code-and-performance-review) |
| PERF-014 | use-case | Rolling updates | Rolling update duration for six replicas | 🟢 PASS | [Code and performance review](evidence/performance/PERF-014.md#code-and-performance-review) |
| PERF-015 | use-case | Failure handling and rescheduling | Lost machine's stateless instances serve elsewhere | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-015.md#code-and-performance-review) |
| PERF-016 | use-case | Pod networking | Overlay throughput and latency versus host | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-016.md#code-and-performance-review) |
| PERF-017 | use-case | Service discovery | Pod DNS lookup latency | 🔴 FAIL | [Code and performance review](evidence/performance/PERF-017.md#code-and-performance-review) |
| PERF-018 | use-case | Ingress and routes | Ingress overhead against the proxy alone | 🟢 PASS | [Code and performance review](evidence/performance/PERF-018.md#code-and-performance-review) |
| PERF-019 | use-case | Ingress and routes | Route serves a new image after update | 🟢 PASS | [Code and performance review](evidence/performance/PERF-019.md#code-and-performance-review) |
| PERF-020 | use-case | Jobs | Job start latency versus k3s and Nomad | 🟢 PASS | [Code and performance review](evidence/performance/PERF-020.md#code-and-performance-review) |
| PERF-021 | use-case | Crons | Cron firing delay with twenty crons | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-021.md#code-and-performance-review) |
| PERF-022 | use-case | Webhooks | Event to webhook delivery latency | 🟢 PASS | [Code and performance review](evidence/performance/PERF-022.md#code-and-performance-review) |
| PERF-023 | use-case | Pod autoscaling | Autoscaler reaction to a CPU spike | 🟢 PASS | [Code and performance review](evidence/performance/PERF-023.md#code-and-performance-review) |
| PERF-024 | use-case | Backup and restore | Backup and restore time for a fixed state | 🟡 PARTIAL_PASS | [Code and performance review](evidence/performance/PERF-024.md#code-and-performance-review) |

### Recovery

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| REC-001 | invariant | Installation and daemon lifecycle | Daemon restart adopts containers and restarts none | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-001.md#code-and-performance-review) |
| REC-002 | invariant | Installation and daemon lifecycle | Binary replaced in place keeps workloads and state | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-002.md#code-and-performance-review) |
| REC-003 | liveness | Cluster bootstrap and enrolment | Crashed joiner completes its enrolment | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-003.md#code-and-performance-review) |
| REC-004 | liveness | Membership and failure detection | Healed machine becomes eligible again | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-004.md#code-and-performance-review) |
| REC-005 | invariant | Consensus and replicated state | No acknowledged write is lost | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-005.md#code-and-performance-review) |
| REC-006 | invariant | Consensus and replicated state | Crash mid-apply leaves an entry boundary | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-006.md#code-and-performance-review) |
| REC-007 | liveness | Consensus and replicated state | Lagging standby catches up within a minute | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-007.md#code-and-performance-review) |
| REC-008 | liveness | Machine management | Removed machine cleans up and stops on return | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-008.md#code-and-performance-review) |
| REC-009 | liveness | Machine management | Drain resumes after a daemon restart | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-009.md#code-and-performance-review) |
| REC-010 | use-case | Machine management | Forced leave removes a never-joined record | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-010.md#code-and-performance-review) |
| REC-011 | liveness | Scheduling and placement | Pending instance runs once faults stop | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-011.md#code-and-performance-review) |
| REC-012 | liveness | Rolling updates | Rolling update resumes after a leader change | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-012.md#code-and-performance-review) |
| REC-013 | liveness | Container runtime and images | Runtime restart brings every instance back once | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-013.md#code-and-performance-review) |
| REC-014 | invariant | Machine reconciliation | Crash between start and record leaves no duplicate | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-014.md#code-and-performance-review) |
| REC-015 | liveness | Machine reconciliation | Reboot starts stateless instances from the cache | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-015.md#code-and-performance-review) |
| REC-016 | invariant | Machine reconciliation | Stateful starts only after a voter confirms | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-016.md#code-and-performance-review) |
| REC-017 | liveness | Machine reconciliation | View digest mismatch heals with a full view | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-017.md#code-and-performance-review) |
| REC-018 | liveness | Failure handling and rescheduling | Stale copy is removed after a partition heals | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-018.md#code-and-performance-review) |
| REC-019 | liveness | Ingress and routes | Lost ingress proxy is reconfigured and serves | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-019.md#code-and-performance-review) |
| REC-020 | invariant | Storage and volumes | Volume data survives restarts on its home machine | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-020.md#code-and-performance-review) |
| REC-021 | liveness | Crons | Recorded occurrence starts once after leader crash | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-021.md#code-and-performance-review) |
| REC-022 | invariant | Crons | Explicit cutoff records at most one missed occurrence | 🟢 PASS | [Code and performance review](evidence/recovery/REC-022.md#code-and-performance-review) |
| REC-023 | invariant | Events | Event watch resumes without a gap | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-023.md#code-and-performance-review) |
| REC-024 | liveness | Webhooks | Webhook resumes from the committed cursor after leader loss | 🟢 PASS | [Code and performance review](evidence/recovery/REC-024.md#code-and-performance-review) |
| REC-025 | liveness | Webhooks | Daemon webhook resumes after its daemon restarts | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-025.md#code-and-performance-review) |
| REC-026 | use-case | Backup and restore | Backup then restore reproduces control state | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-026.md#code-and-performance-review) |
| REC-027 | liveness | Backup and restore | Restore after quorum loss runs workloads again | 🟡 PARTIAL_PASS | [Code and performance review](evidence/recovery/REC-027.md#code-and-performance-review) |
| REC-028 | invariant | Backup and restore | Restored cluster fences remnants of the old one | ⛔ BLOCKED | [Code and performance review](evidence/recovery/REC-028.md#code-and-performance-review) |

### Resource management

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| RES-001 | invariant | Installation and daemon lifecycle | Daemon footprint does not grow under churn | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-001.md#code-and-performance-review) |
| RES-002 | invariant | Consensus and replicated state | Replicated log compacted so voter disk stays bounded | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-002.md#code-and-performance-review) |
| RES-003 | invariant | Machine management | Allocatable equals capacity minus fixed reservation | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-003.md#code-and-performance-review) |
| RES-004 | invariant | Machine management | Leave and uninstall leave no network residue | 🔴 FAIL | [Code and performance review](evidence/resource_management/RES-004.md#code-and-performance-review) |
| RES-005 | invariant | Admin API | Idempotency keys expire after 24 hours | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-005.md#code-and-performance-review) |
| RES-006 | invariant | App and pod lifecycle | No leaked reservation after any release path | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-006.md#code-and-performance-review) |
| RES-007 | liveness | App and pod lifecycle | App delete leaves no network or volume orphans | 🔴 FAIL | [Code and performance review](evidence/resource_management/RES-007.md#code-and-performance-review) |
| RES-008 | invariant | App and pod lifecycle | App quota is never exceeded | 🔴 FAIL | [Code and performance review](evidence/resource_management/RES-008.md#code-and-performance-review) |
| RES-009 | invariant | Scheduling and placement | Reservations never exceed allocatable even from stale leaders | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-009.md#code-and-performance-review) |
| RES-010 | invariant | Scheduling and placement | CPU requests rounded up to whole millicores | 🔴 FAIL | [Code and performance review](evidence/resource_management/RES-010.md#code-and-performance-review) |
| RES-011 | invariant | Scheduling and placement | Exactly one capacity event per shortage | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-011.md#code-and-performance-review) |
| RES-012 | use-case | Container runtime and images | Memory limit enforced and kill reported | ⛔ BLOCKED | [Code and performance review](evidence/resource_management/RES-012.md#code-and-performance-review) |
| RES-013 | use-case | Container runtime and images | CPU use throttled to its limit | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-013.md#code-and-performance-review) |
| RES-014 | invariant | Container runtime and images | Unused images and stopped containers are collected | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-014.md#code-and-performance-review) |
| RES-015 | invariant | Container runtime and images | Container log storage is capped per container | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-015.md#code-and-performance-review) |
| RES-016 | invariant | Machine reconciliation | No physical overcommit from stale copies on rejoin | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-016.md#code-and-performance-review) |
| RES-017 | invariant | Pod networking | Address blocks and instance addresses never collide | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-017.md#code-and-performance-review) |
| RES-018 | invariant | Storage and volumes | Retained volumes stay listed until deleted | 🔴 FAIL | [Code and performance review](evidence/resource_management/RES-018.md#code-and-performance-review) |
| RES-019 | invariant | Jobs | Job run logs bounded in size and age | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-019.md#code-and-performance-review) |
| RES-020 | invariant | Events | Event log trimmed never past webhook cursors | 🟢 PASS | [Code and performance review](evidence/resource_management/RES-020.md#code-and-performance-review) |
| RES-021 | invariant | Machine autoscaling | Capacity requests cover each shortage at most once | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-021.md#code-and-performance-review) |
| RES-022 | invariant | Machine autoscaling | Scale-down never terminates busy machines or voters | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-022.md#code-and-performance-review) |
| RES-023 | invariant | Machine autoscaling | Expansion never exceeds max_machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/resource_management/RES-023.md#code-and-performance-review) |

### Scalability

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| SCA-001 | invariant | Membership and failure detection | Membership traffic per probe bounded at any size | 🔴 FAIL | [Code and performance review](evidence/scalability/SCA-001.md#code-and-performance-review) |
| SCA-002 | liveness | Membership and failure detection | Crash detected everywhere within logarithmic periods | 🔴 FAIL | [Code and performance review](evidence/scalability/SCA-002.md#code-and-performance-review) |
| SCA-003 | invariant | Membership and failure detection | No false removal at 2000 members under loss | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-003.md#code-and-performance-review) |
| SCA-004 | invariant | Membership and failure detection | Join member-list pull bounded | 🔴 FAIL | [Code and performance review](evidence/scalability/SCA-004.md#code-and-performance-review) |
| SCA-005 | invariant | Consensus and replicated state | Plain members hold no replicated log | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-005.md#code-and-performance-review) |
| SCA-006 | invariant | Consensus and replicated state | State store and backup grow linearly | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-006.md#code-and-performance-review) |
| SCA-007 | use-case | Admin API | Admin API p99 under 1 s at size | 🔴 FAIL | [Code and performance review](evidence/scalability/SCA-007.md#code-and-performance-review) |
| SCA-008 | invariant | Admin API | Lists paginate at size without gaps or repeats | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-008.md#code-and-performance-review) |
| SCA-009 | invariant | Blueprint management | Small-change commit latency independent of totals | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-009.md#code-and-performance-review) |
| SCA-010 | liveness | Scheduling and placement | 5000 instances placed within 60 s | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-010.md#code-and-performance-review) |
| SCA-011 | invariant | Scheduling and placement | Scheduler and capacity passes linear in size | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-011.md#code-and-performance-review) |
| SCA-012 | invariant | Scheduling and placement | No invariant broken at size under churn | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-012.md#code-and-performance-review) |
| SCA-013 | liveness | Machine reconciliation | Observed state converges within 60 s at size | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-013.md#code-and-performance-review) |
| SCA-014 | invariant | Machine reconciliation | Machine view bounded by what its pods reach | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-014.md#code-and-performance-review) |
| SCA-015 | invariant | Machine reconciliation | Member connections bounded whatever the cluster size | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-015.md#code-and-performance-review) |
| SCA-016 | invariant | Pod networking | Overlay entries follow reachable peers only | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-016.md#code-and-performance-review) |
| SCA-017 | invariant | Events | Large event backlog streams in bounded memory | 🟡 PARTIAL_PASS | [Code and performance review](evidence/scalability/SCA-017.md#code-and-performance-review) |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| SEC-001 | invariant | Installation and daemon lifecycle | Host exposes only documented ports | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-001.md#code-and-performance-review) |
| SEC-002 | invariant | Cluster bootstrap and enrolment | No enrolment without a valid join token | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-002.md#code-and-performance-review) |
| SEC-003 | invariant | Cluster bootstrap and enrolment | Revoked join token rejects retries | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-003.md#code-and-performance-review) |
| SEC-004 | invariant | Cluster bootstrap and enrolment | Joiner pins the cluster CA fingerprint | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-004.md#code-and-performance-review) |
| SEC-005 | invariant | Cluster bootstrap and enrolment | Cluster keys reach only recorded machines | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-005.md#code-and-performance-review) |
| SEC-006 | invariant | Membership and failure detection | Forged or replayed gossip changes nothing | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-006.md#code-and-performance-review) |
| SEC-007 | invariant | Admin API | Cluster port speaks only TLS 1.2 or later | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-007.md#code-and-performance-review) |
| SEC-008 | invariant | Admin API | Unauthenticated floods never starve consensus | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-008.md#code-and-performance-review) |
| SEC-009 | invariant | Admin API | Idempotency keys never cross tokens | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-009.md#code-and-performance-review) |
| SEC-010 | invariant | CLI | Remote CLI verifies the cluster CA | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-010.md#code-and-performance-review) |
| SEC-011 | invariant | Container runtime and images | Pod containers get no host privileges | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-011.md#code-and-performance-review) |
| SEC-012 | invariant | Container runtime and images | Pod process count is capped | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-012.md#code-and-performance-review) |
| SEC-013 | invariant | Pod networking | Pod traffic origin cannot be forged | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-013.md#code-and-performance-review) |
| SEC-014 | invariant | Pod networking | Pods cannot reach host-local services | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-014.md#code-and-performance-review) |
| SEC-015 | invariant | Pod networking | Pods cannot inject into overlay ports | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-015.md#code-and-performance-review) |
| SEC-016 | invariant | Network policy | Cross-app traffic denied without a Connection | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-016.md#code-and-performance-review) |
| SEC-017 | invariant | Network policy | Reused pod address inherits no old allow rule | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-017.md#code-and-performance-review) |
| SEC-018 | liveness | Network policy | Deleted Connection stops its traffic within 5 s | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-018.md#code-and-performance-review) |
| SEC-019 | invariant | Network policy | Policy changes never admit a denied flow | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-019.md#code-and-performance-review) |
| SEC-020 | invariant | Network policy | Foreign host firewall rules left intact | ⛔ BLOCKED | [Code and performance review](evidence/security/SEC-020.md#code-and-performance-review) |
| SEC-021 | invariant | Storage and volumes | Hostpath volumes confined to safe host paths | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-021.md#code-and-performance-review) |
| SEC-022 | invariant | Secrets | Secret values never pass through arguments | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-022.md#code-and-performance-review) |
| SEC-023 | use-case | Secrets | Deleting a secret removes its value | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-023.md#code-and-performance-review) |
| SEC-024 | use-case | Secrets | Secret reaches containers as named variable | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-024.md#code-and-performance-review) |
| SEC-025 | use-case | Secrets | Rotation rolls out every referencing pod | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-025.md#code-and-performance-review) |
| SEC-026 | invariant | Secrets | No plaintext credentials at rest | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-026.md#code-and-performance-review) |
| SEC-027 | invariant | Secrets | No secret value in any output | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-027.md#code-and-performance-review) |
| SEC-028 | invariant | Authentication and authorization | Requests without a valid token are refused | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-028.md#code-and-performance-review) |
| SEC-029 | liveness | Authentication and authorization | Token revocation applies within 5 s | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-029.md#code-and-performance-review) |
| SEC-030 | liveness | Authentication and authorization | Role changes apply within 5 s | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-030.md#code-and-performance-review) |
| SEC-031 | invariant | Authentication and authorization | Join token refused outside enrolment | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-031.md#code-and-performance-review) |
| SEC-032 | invariant | Authentication and authorization | Token secret shown once and stored hashed | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-032.md#code-and-performance-review) |
| SEC-033 | invariant | Authentication and authorization | Read role cannot change state | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-033.md#code-and-performance-review) |
| SEC-034 | use-case | Authentication and authorization | Custom roles grant only listed permissions | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-034.md#code-and-performance-review) |
| SEC-035 | invariant | Authentication and authorization | Local socket restricted to root | 🟢 PASS | [Code and performance review](evidence/security/SEC-035.md#code-and-performance-review) |
| SEC-036 | invariant | Authentication and authorization | Peer API admits only cluster certificates | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-036.md#code-and-performance-review) |
| SEC-037 | use-case | Authentication and authorization | Issued certificates pass strict X.509 verification | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-037.md#code-and-performance-review) |
| SEC-038 | invariant | Authentication and authorization | Cluster certificates never lapse in service | 🔴 FAIL | [Code and performance review](evidence/security/SEC-038.md#code-and-performance-review) |
| SEC-039 | invariant | Webhooks | Webhook deliveries are signed and verifiable | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-039.md#code-and-performance-review) |
| SEC-040 | invariant | Webhooks | Webhook URLs cannot target daemon endpoints | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-040.md#code-and-performance-review) |
| SEC-041 | invariant | Backup and restore | Backup is admin-only and created 0600 | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-041.md#code-and-performance-review) |
| SEC-042 | invariant | Observability | Security actions leave an audit trail | 🔴 FAIL | [Code and performance review](evidence/security/SEC-042.md#code-and-performance-review) |
| SEC-043 | invariant | Observability | Repeated authentication failures are reported | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/SEC-043.md#code-and-performance-review) |

## 5. Failed guarantees

- CON-009 Nothing of a deleted pod survives racing changes. [Code and performance review](evidence/concurrency/CON-009.md#code-and-performance-review)
- CON-014 One surge at most when scales race rollouts. [Code and performance review](evidence/concurrency/CON-014.md#code-and-performance-review)
- CON-019 Concurrent rotations: the last commit wins. [Code and performance review](evidence/concurrency/CON-019.md#code-and-performance-review)
- COR-035 Stop keeps the spec, start restores it. [Code and performance review](evidence/correctness/COR-035.md#code-and-performance-review)
- COR-054 Readiness check sets the Ready status. [Code and performance review](evidence/correctness/COR-054.md#code-and-performance-review)
- COR-086 Ephemeral and memory volumes start empty. [Code and performance review](evidence/correctness/COR-086.md#code-and-performance-review)
- COR-101 Manual run starts one run now. [Code and performance review](evidence/correctness/COR-101.md#code-and-performance-review)
- COR-127 Metrics report usage per instance. [Code and performance review](evidence/correctness/COR-127.md#code-and-performance-review)
- EDGE-003 Init or join on enrolled machine refused. [Code and performance review](evidence/edge_cases/EDGE-003.md#code-and-performance-review)
- EDGE-005 Leaving the only voter refused. [Code and performance review](evidence/edge_cases/EDGE-005.md#code-and-performance-review)
- EDGE-010 Malformed blueprint rejected whole. [Code and performance review](evidence/edge_cases/EDGE-010.md#code-and-performance-review)
- EDGE-012 Dangling references and dependency cycles refused. [Code and performance review](evidence/edge_cases/EDGE-012.md#code-and-performance-review)
- EDGE-013 Conflicting declarations refused. [Code and performance review](evidence/edge_cases/EDGE-013.md#code-and-performance-review)
- EDGE-016 Deleting a referenced resource refused. [Code and performance review](evidence/edge_cases/EDGE-016.md#code-and-performance-review)
- EDGE-019 Deleting an app with running jobs. [Code and performance review](evidence/edge_cases/EDGE-019.md#code-and-performance-review)
- EDGE-023 Single-retry check with long timeout. [Code and performance review](evidence/edge_cases/EDGE-023.md#code-and-performance-review)
- EDGE-024 Unsatisfiable volume resize refused. [Code and performance review](evidence/edge_cases/EDGE-024.md#code-and-performance-review)
- FT-014 A stalled image pull never blocks its machine. [Code and performance review](evidence/fault_tolerance/FT-014.md#code-and-performance-review)
- FT-029 Job attempt on an unreachable machine is unknown. [Code and performance review](evidence/fault_tolerance/FT-029.md#code-and-performance-review)
- FT-036 Local status answers without a quorum. [Code and performance review](evidence/fault_tolerance/FT-036.md#code-and-performance-review)
- IDM-013 Repeated acknowledge or fail changes nothing. [Code and performance review](evidence/idempotency/IDM-013.md#code-and-performance-review)
- PERF-007 Leader failover gap seen by a client. [Code and performance review](evidence/performance/PERF-007.md#code-and-performance-review)
- PERF-008 Admin API read and write latency. [Code and performance review](evidence/performance/PERF-008.md#code-and-performance-review)
- PERF-011 Pod startup latency with a cached image. [Code and performance review](evidence/performance/PERF-011.md#code-and-performance-review)
- PERF-017 Pod DNS lookup latency. [Code and performance review](evidence/performance/PERF-017.md#code-and-performance-review)
- RES-004 Leave and uninstall leave no network residue. [Code and performance review](evidence/resource_management/RES-004.md#code-and-performance-review)
- RES-007 App delete leaves no network or volume orphans. [Code and performance review](evidence/resource_management/RES-007.md#code-and-performance-review)
- RES-008 App quota is never exceeded. [Code and performance review](evidence/resource_management/RES-008.md#code-and-performance-review)
- RES-010 CPU requests rounded up to whole millicores. [Code and performance review](evidence/resource_management/RES-010.md#code-and-performance-review)
- RES-018 Retained volumes stay listed until deleted. [Code and performance review](evidence/resource_management/RES-018.md#code-and-performance-review)
- SCA-001 Membership traffic per probe bounded at any size. [Code and performance review](evidence/scalability/SCA-001.md#code-and-performance-review)
- SCA-002 Crash detected everywhere within logarithmic periods. [Code and performance review](evidence/scalability/SCA-002.md#code-and-performance-review)
- SCA-004 Join member-list pull bounded. [Code and performance review](evidence/scalability/SCA-004.md#code-and-performance-review)
- SCA-007 Admin API p99 under 1 s at size. [Code and performance review](evidence/scalability/SCA-007.md#code-and-performance-review)
- SEC-038 Cluster certificates never lapse in service. [Code and performance review](evidence/security/SEC-038.md#code-and-performance-review)
- SEC-042 Security actions leave an audit trail. [Code and performance review](evidence/security/SEC-042.md#code-and-performance-review)

## 6. Unverified guarantees

319 guarantees remain unverified. Each reviewed guarantee's evidence file lists its outstanding criteria.

## 7. Acceptance

| Requirement | Satisfied |
| --- | --- |
| Every rubric record has been reviewed | YES |
| Every guarantee has passed | NO |

**Final verdict:** NOT ACCEPTED
