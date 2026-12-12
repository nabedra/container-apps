# Correctness Review: daemon and CLI (`nca`), 1.1.0 public beta

| Metadata | Value |
| --- | --- |
| Repository | nabedra/container-apps |
| Rubric base commit | `1679cde` (this file is regenerated with the rubric consolidation, see the branch head) |
| Branch | `rubrics/1.1.0` |
| Product code reviewed | tree `01d8c6e` of `release/1.1.0`: the launch-set records only (see section 4 and [LAUNCH-SET-1.1.0.md](../LAUNCH-SET-1.1.0.md)) |
| Review | Launch-set evidence pass, 2026-12-11 |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🕓 PENDING | ⛔ BLOCKED | 🟡 PARTIAL_PASS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| **411** | **24** | **0** | **387** | **0** | **0** |

Verified for 1.1.0 so far: the 24 launch-set records of this file. The initial campaign used `01d8c6e` of `release/1.1.0`. The evidence for COR-082, COR-317, and SEC-202 includes later release retests. Every other record is PENDING. The column "1.0.0 result" keeps the verdicts for the 1.0.0 code.

By type: 159 use-case, 208 invariant, 44 liveness.

Rubric provenance against the 1.0.0 rubrics of `release/1.1.0`: 79 unchanged, 233 reworded or narrowed, 99 new; 77 retired (see [RETIRED-1.1.0.md](RETIRED-1.1.0.md)).

Beta blockers: 141 of 411 records (the lists are in [BETA-BLOCKERS.md](../BETA-BLOCKERS.md)).

1.0.0 results of the records that existed before: ⛔ BLOCKED 25, 🔴 FAIL 13, 🕓 PENDING 10, 🟡 PARTIAL_PASS 218, 🟢 PASS 46.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cluster bootstrap and enrolment | 17 | 4 | 0 | 13 | 0 | 0 |
| Machine management | 16 | 0 | 0 | 16 | 0 | 0 |
| Admin API | 21 | 0 | 0 | 21 | 0 | 0 |
| Deployments | 8 | 0 | 0 | 8 | 0 | 0 |
| App lifecycle | 5 | 0 | 0 | 5 | 0 | 0 |
| Scheduling and placement | 13 | 0 | 0 | 13 | 0 | 0 |
| Rolling updates | 4 | 0 | 0 | 4 | 0 | 0 |
| Machine reconciliation | 20 | 0 | 0 | 20 | 0 | 0 |
| Secrets | 8 | 1 | 0 | 7 | 0 | 0 |
| Crons | 18 | 1 | 0 | 17 | 0 | 0 |
| Webhooks | 13 | 0 | 0 | 13 | 0 | 0 |
| Deploy semantics | 13 | 2 | 0 | 11 | 0 | 0 |
| Volumes | 11 | 1 | 0 | 10 | 0 | 0 |
| Handlers | 8 | 1 | 0 | 7 | 0 | 0 |
| Membership and failure detection | 10 | 0 | 0 | 10 | 0 | 0 |
| Consensus and replicated state | 27 | 0 | 0 | 27 | 0 | 0 |
| Installation and daemon lifecycle | 16 | 0 | 0 | 16 | 0 | 0 |
| CLI | 4 | 0 | 0 | 4 | 0 | 0 |
| App deployment | 4 | 0 | 0 | 4 | 0 | 0 |
| App and pod lifecycle | 12 | 2 | 0 | 10 | 0 | 0 |
| Health checks and stopping | 2 | 0 | 0 | 2 | 0 | 0 |
| Container runtime and images | 16 | 1 | 0 | 15 | 0 | 0 |
| Pod networking | 12 | 0 | 0 | 12 | 0 | 0 |
| Service discovery | 4 | 0 | 0 | 4 | 0 | 0 |
| Network policy | 6 | 0 | 0 | 6 | 0 | 0 |
| Ingress and routes | 12 | 2 | 0 | 10 | 0 | 0 |
| Storage and volumes | 4 | 1 | 0 | 3 | 0 | 0 |
| Crons and runs | 5 | 0 | 0 | 5 | 0 | 0 |
| Events | 8 | 0 | 0 | 8 | 0 | 0 |
| Backup and restore | 9 | 0 | 0 | 9 | 0 | 0 |
| Observability | 6 | 1 | 0 | 5 | 0 | 0 |
| Credentials and connection | 4 | 1 | 0 | 3 | 0 | 0 |
| Rollouts and readiness | 4 | 1 | 0 | 3 | 0 | 0 |
| Pod runtime | 4 | 2 | 0 | 2 | 0 | 0 |
| Registries | 1 | 0 | 0 | 1 | 0 | 0 |
| Events and webhooks | 2 | 0 | 0 | 2 | 0 | 0 |
| Migration and versioning | 3 | 0 | 0 | 3 | 0 | 0 |
| App autoscaling | 7 | 1 | 0 | 6 | 0 | 0 |
| Machines and capacity | 5 | 0 | 0 | 5 | 0 | 0 |
| Scheduling | 2 | 0 | 0 | 2 | 0 | 0 |
| Machine autoscaling events | 7 | 0 | 0 | 7 | 0 | 0 |
| Usage metering | 5 | 0 | 0 | 5 | 0 | 0 |
| Costs | 6 | 0 | 0 | 6 | 0 | 0 |
| AWS handler image | 1 | 0 | 0 | 1 | 0 | 0 |
| Authentication and authorization | 9 | 0 | 0 | 9 | 0 | 0 |
| Tokens and scopes | 6 | 2 | 0 | 4 | 0 | 0 |
| Failure handling and rescheduling | 6 | 0 | 0 | 6 | 0 | 0 |
| Lifecycle | 1 | 0 | 0 | 1 | 0 | 0 |
| Usage replication | 4 | 0 | 0 | 4 | 0 | 0 |
| Blueprint management | 1 | 0 | 0 | 1 | 0 | 0 |
| Connections and DNS | 1 | 0 | 0 | 1 | 0 | 0 |
| **Total** | **411** | **24** | **0** | **387** | **0** | **0** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Concurrency](rubrics/concurrency.csv) | 21 | 0 | 0 | 21 | 0 | 0 |
| [Coordination](rubrics/coordination.csv) | 19 | 0 | 0 | 19 | 0 | 0 |
| [Correctness](rubrics/correctness.csv) | 130 | 0 | 0 | 130 | 0 | 0 |
| [Edge cases](rubrics/edge_cases.csv) | 42 | 0 | 0 | 42 | 0 | 0 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 41 | 0 | 0 | 41 | 0 | 0 |
| [Idempotency](rubrics/idempotency.csv) | 16 | 0 | 0 | 16 | 0 | 0 |
| [Performance](rubrics/performance.csv) | 24 | 0 | 0 | 24 | 0 | 0 |
| [Recovery](rubrics/recovery.csv) | 29 | 0 | 0 | 29 | 0 | 0 |
| [Resource management](rubrics/resource_management.csv) | 24 | 0 | 0 | 24 | 0 | 0 |
| [Scalability](rubrics/scalability.csv) | 17 | 0 | 0 | 17 | 0 | 0 |
| [Security](rubrics/security.csv) | 48 | 0 | 0 | 48 | 0 | 0 |
| **Total** | **411** | **0** | **0** | **411** | **0** | **0** |

## 4. Guarantee status

Rubric change is the change against the 1.0.0 rubric of `release/1.1.0` (unchanged, reworded, new). "Blocker" marks the records that block the 1.1.0 public beta. The 1.0.0 evidence link is kept for records that had evidence; it proves nothing about 1.1.0.


### Concurrency

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CON-001 | invariant | Cluster bootstrap and enrolment | Concurrent joins never exceed token uses | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/concurrency/CON-001.md) |
| CON-002 | invariant | Machine management | A leave never removes a machine holding allocations | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-002.md) |
| CON-003 | liveness | Machine management | Concurrent drains finish without placing on drained machines | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/concurrency/CON-003.md) |
| CON-005 | invariant | Admin API | Concurrent deploys of one id leave one whole spec | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-005.md) |
| CON-006 | invariant | Deployments | A conditional deploy and rollback of one app race to one winner and identical deploys stay unchanged | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/concurrency/CON-006.md) |
| CON-007 | invariant | App lifecycle | A deploy racing a runtime write never mixes them | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-007.md) |
| CON-008 | invariant | App lifecycle | Concurrent scale changes settle on the last commit | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-008.md) |
| CON-009 | invariant | App lifecycle | Nothing of a removed app survives racing changes | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/concurrency/CON-009.md) |
| CON-010 | invariant | Scheduling and placement | Stale placements never land on ineligible machines | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-010.md) |
| CON-012 | invariant | Scheduling and placement | Late or repeated placements never add an owner | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-012.md) |
| CON-013 | invariant | Rolling updates | Only the current generation starts at its digest | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-013.md) |
| CON-014 | invariant | Rolling updates | One surge at most when scale changes race rollouts | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/concurrency/CON-014.md) |
| CON-016 | invariant | Machine reconciliation | Late or reordered view deltas never revive releases | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-016.md) |
| CON-017 | invariant | Machine reconciliation | Stale status reports never touch the current allocation | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-017.md) |
| CON-018 | invariant | Secrets | One secret version per pod generation | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-018.md) |
| CON-019 | invariant | Secrets | Concurrent rotations: the last commit wins | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/concurrency/CON-019.md) |
| CON-020 | invariant | Crons | Two leaders record one run per occurrence | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-020.md) |
| CON-021 | invariant | Webhooks | Two delivering leaders never move a cursor back | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/concurrency/CON-021.md) |
| CON-201 | invariant | Deploy semantics | A stale expected_revision commits nothing and one writer wins | 🕓 PENDING | yes | new | n/a | none |
| CON-301 | invariant | Volumes | A persistent slot never has two pods mounting its volume | 🕓 PENDING | yes | new | n/a | none |
| CON-302 | invariant | Handlers | An app's handler runs go one at a time in commit order | 🕓 PENDING | yes | new | n/a | none |

### Coordination

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| COO-001 | liveness | Membership and failure detection | Joins and leaves reach every live member | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-001.md) |
| COO-002 | invariant | Membership and failure detection | SWIM verdicts never change committed machine records | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-002.md) |
| COO-003 | invariant | Consensus and replicated state | At most one leader per term | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-003.md) |
| COO-004 | invariant | Consensus and replicated state | Acknowledged writes are linearizable | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-004.md) |
| COO-005 | invariant | Consensus and replicated state | Reads through an endpoint see writes made there | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-005.md) |
| COO-006 | use-case | Consensus and replicated state | Writes sent to a standby or a plain member reach the leader | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-006.md) |
| COO-007 | invariant | Consensus and replicated state | Voters hold identical state at equal positions | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-007.md) |
| COO-008 | invariant | Consensus and replicated state | Batched commands are judged one by one | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-008.md) |
| COO-009 | invariant | Consensus and replicated state | A storage fault fails the whole entry | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-009.md) |
| COO-010 | invariant | Consensus and replicated state | Heartbeats never wait behind bulk traffic | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-010.md) |
| COO-011 | invariant | Consensus and replicated state | Member view matches committed state at its position | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-011.md) |
| COO-012 | invariant | Consensus and replicated state | Voter set is bounded and explicitly admitted | 🕓 PENDING | yes | unchanged | 🕓 PENDING | [1.0.0](evidence/coordination/COO-012.md) |
| COO-013 | invariant | Consensus and replicated state | Standby promoted only when caught up | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-013.md) |
| COO-014 | liveness | Consensus and replicated state | A leaving voter is replaced by a standby | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-014.md) |
| COO-015 | invariant | Consensus and replicated state | Voter set changes only by operator command | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-015.md) |
| COO-016 | invariant | Consensus and replicated state | Quorum preserved at every voter change | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-016.md) |
| COO-017 | invariant | Consensus and replicated state | Removed voter answers unavailable and never gone | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-017.md) |
| COO-018 | invariant | Consensus and replicated state | Removed voter has no effect on consensus | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-018.md) |
| COO-019 | use-case | Machine management | No operation needs the init machine | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/coordination/COO-019.md) |

### Correctness

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| COR-001 | use-case | Installation and daemon lifecycle | Install on a host with only Docker | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-001.md) |
| COR-002 | use-case | Installation and daemon lifecycle | Uninstall removes the unit and keeps data | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-002.md) |
| COR-003 | use-case | Installation and daemon lifecycle | Daemon control commands spare workloads | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-003.md) |
| COR-004 | use-case | Installation and daemon lifecycle | Missing host prerequisites are refused by name | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-004.md) |
| COR-005 | invariant | Installation and daemon lifecycle | Daemon never needs Python at runtime | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-005.md) |
| COR-006 | invariant | Installation and daemon lifecycle | No cloud provider API or credential in the daemon | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-006.md) |
| COR-007 | use-case | Cluster bootstrap and enrolment | Init creates a one-voter cluster | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-007.md) |
| COR-008 | use-case | Cluster bootstrap and enrolment | Init assigns a block from the pod CIDR | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-008.md) |
| COR-009 | use-case | Cluster bootstrap and enrolment | Init machine serves routes as ingress | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-009.md) |
| COR-010 | use-case | Cluster bootstrap and enrolment | Join enrols a machine through any member | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-010.md) |
| COR-011 | use-case | Cluster bootstrap and enrolment | Three enrolled controllers show three voters | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-011.md) |
| COR-012 | use-case | Machine management | Machine list and get report inventory | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-012.md) |
| COR-013 | use-case | Machine management | Label sets one machine label | 🕓 PENDING | yes | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-013.md) |
| COR-014 | use-case | Machine management | Labels never affect scheduling or running pods | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-014.md) |
| COR-016 | use-case | Machine management | Drain moves every pod off | 🕓 PENDING | yes | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-016.md) |
| COR-018 | use-case | Machine management | Leave removes a machine for good | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-018.md) |
| COR-019 | liveness | Machine management | Drain and leave finish despite a running cron run | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-019.md) |
| COR-020 | use-case | Admin API | Errors share one body and code set | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-020.md) |
| COR-021 | use-case | Admin API | Lists page with limit and page_token | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-021.md) |
| COR-022 | use-case | Admin API | expected_revision guards each write | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-022.md) |
| COR-023 | use-case | Admin API | One declaration JSON format round-trips | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-023.md) |
| COR-024 | use-case | Admin API | Socket and TLS port serve one API | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-024.md) |
| COR-025 | use-case | CLI | Every --json output is the API body | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-025.md) |
| COR-026 | use-case | CLI | Exit status reports success or failure | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-026.md) |
| COR-027 | use-case | CLI | Contexts select the target cluster | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-027.md) |
| COR-029 | use-case | App deployment | A changing deploy commits exactly one new revision | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-029.md) |
| COR-030 | use-case | App deployment | Rollback keeps retained volumes and leaves other apps alone | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-030.md) |
| COR-031 | invariant | App deployment | App history is append-only | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-031.md) |
| COR-034 | use-case | App and pod lifecycle | Two-app deploy runs on three machines | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-034.md) |
| COR-035 | use-case | App and pod lifecycle | Stop keeps the declaration, start restores it | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-035.md) |
| COR-036 | use-case | App and pod lifecycle | Restart replaces every pod once | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-036.md) |
| COR-037 | use-case | App and pod lifecycle | Remove deletes every container of the app | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-037.md) |
| COR-038 | use-case | App and pod lifecycle | Scale changes add and release the highest slots | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-038.md) |
| COR-040 | use-case | App and pod lifecycle | Pod states follow one documented sequence | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-040.md) |
| COR-041 | use-case | App and pod lifecycle | Container receives declared command and env | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-041.md) |
| COR-043 | invariant | App and pod lifecycle | App generation numbers are never reused | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-043.md) |
| COR-044 | use-case | Scheduling and placement | Placement honours every reserved resource | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-044.md) |
| COR-047 | invariant | Scheduling and placement | A pod only runs on a machine whose architecture its image supports | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-047.md) |
| COR-055 | use-case | Health checks and stopping | Liveness failures restart the container | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-055.md) |
| COR-056 | use-case | Health checks and stopping | Probe failures right after start trigger no restart | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-056.md) |
| COR-060 | use-case | Container runtime and images | Image resolve reports the current digest | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-060.md) |
| COR-061 | use-case | Container runtime and images | Private registry logins authenticate pulls | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-061.md) |
| COR-062 | use-case | Container runtime and images | Pod logs read and follow | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-062.md) |
| COR-063 | use-case | Container runtime and images | Replaced container's last output stays readable | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-063.md) |
| COR-065 | use-case | Machine reconciliation | Containers carry labels naming their allocation | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-065.md) |
| COR-066 | invariant | Machine reconciliation | Machine starts only its listed allocations | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-066.md) |
| COR-067 | invariant | Machine reconciliation | Containers without nca labels are untouched | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-067.md) |
| COR-068 | liveness | Machine reconciliation | Missing or exited listed container runs again | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-068.md) |
| COR-069 | liveness | Machine reconciliation | Unlisted labelled container is removed | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-069.md) |
| COR-070 | use-case | Pod networking | Pod address comes from its machine's block | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-070.md) |
| COR-071 | use-case | Pod networking | Pod traffic keeps its source address | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-071.md) |
| COR-072 | use-case | Pod networking | Pods reach destinations outside the cluster | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-072.md) |
| COR-073 | use-case | Pod networking | Overlay carries full-size packets | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-073.md) |
| COR-074 | use-case | Service discovery | App name answers exactly the ready pods | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-074.md) |
| COR-076 | use-case | Service discovery | Other names go to the host resolver | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-076.md) |
| COR-077 | use-case | Network policy | Same-app traffic allowed on every port | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/correctness/COR-077.md) |
| COR-079 | use-case | Ingress and routes | Route serves its domain and path everywhere | 🟢 PASS | yes | reworded | ⛔ BLOCKED | [1.1.0](evidence/correctness/COR-079.md) |
| COR-080 | use-case | Ingress and routes | HTTPS mode follows the route field | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-080.md) |
| COR-081 | invariant | Ingress and routes | Ingress forwards only to ready pods | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-081.md) |
| COR-082 | use-case | Ingress and routes | Rolling update serves with no failed request | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-082.md) |
| COR-083 | use-case | Ingress and routes | Ingress passes the client address | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-083.md) |
| COR-084 | use-case | Ingress and routes | WebSocket and streamed responses pass through | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-084.md) |
| COR-089 | use-case | Storage and volumes | Volumes appear at their declared path | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-089.md) |
| COR-092 | use-case | Crons and runs | Triggered run completes | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-092.md) |
| COR-093 | invariant | Crons and runs | Run attempts are distinct and bounded | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-093.md) |
| COR-094 | use-case | Crons and runs | Timed out attempt is stopped and counted | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-094.md) |
| COR-095 | use-case | Crons and runs | Cancel ends a run with no retry | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-095.md) |
| COR-096 | use-case | Crons and runs | Run logs readable after the container is gone | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-096.md) |
| COR-098 | use-case | Crons | Overlapping occurrences each get a run | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-098.md) |
| COR-101 | use-case | Crons | Manual run starts one run now | 🟢 PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/correctness/COR-101.md) |
| COR-102 | invariant | Crons | Paused cron fires nothing and never backfills | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-102.md) |
| COR-103 | use-case | Events | App and pod events follow causes | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-103.md) |
| COR-104 | use-case | Events | Route and cron run events follow causes | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-104.md) |
| COR-105 | use-case | Events | Machine and daemon events follow causes | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-105.md) |
| COR-106 | use-case | Events | Event list filters by type and cursor | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-106.md) |
| COR-107 | invariant | Events | Event order is commit order everywhere | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-107.md) |
| COR-108 | liveness | Events | Watch streams every new event | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-108.md) |
| COR-109 | liveness | Webhooks | Subscribed events reach the receiver in order | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-109.md) |
| COR-110 | use-case | Webhooks | Delivery follows the current subscription | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-110.md) |
| COR-111 | use-case | Webhooks | Refused sends are retried with backoff | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-111.md) |
| COR-112 | use-case | Webhooks | Test send makes one delivery | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-112.md) |
| COR-113 | use-case | Webhooks | Daemon webhook delivers its machine's events | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-113.md) |
| COR-124 | use-case | Backup and restore | Backup writes one consistent state copy | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/COR-124.md) |
| COR-125 | use-case | Observability | Cluster status reports leader and counts | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/correctness/COR-125.md) |
| COR-127 | use-case | Observability | Metrics report usage per pod | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/COR-127.md) |
| COR-201 | use-case | Credentials and connection | Issued key is complete and shown once | 🕓 PENDING | yes | new | n/a | none |
| COR-202 | use-case | Credentials and connection | Any trusted controller accepts reads and writes | 🕓 PENDING | yes | new | n/a | none |
| COR-203 | use-case | Deploy semantics | A moving tag changes nothing until an explicit refresh | 🕓 PENDING | yes | new | n/a | none |
| COR-204 | use-case | Deploy semantics | Rollback redeploys the historical digest as a new revision | 🕓 PENDING | yes | new | n/a | none |
| COR-205 | invariant | Deploy semantics | Runtime state is separate from the declaration | 🕓 PENDING | yes | new | n/a | none |
| COR-206 | invariant | Deploy semantics | Deploy never deletes and remove deletes only the named app | 🕓 PENDING | yes | new | n/a | none |
| COR-207 | use-case | Deploy semantics | Batch deploy commits all apps in one revision | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-207.md) |
| COR-208 | invariant | Deploy semantics | Labels, handler, route and connection changes leave pods running | 🕓 PENDING | yes | new | n/a | none |
| COR-209 | use-case | Deploy semantics | Apps are read by app ID with no pod identity | 🕓 PENDING | yes | new | n/a | none |
| COR-210 | invariant | Rollouts and readiness | Rollout order follows the volume type | 🕓 PENDING | yes | new | n/a | none |
| COR-211 | invariant | Rollouts and readiness | Deployment status belongs to its own generation | 🕓 PENDING | yes | new | n/a | none |
| COR-212 | use-case | Pod runtime | The ready probe gates traffic and the live probe gates restarts | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-212.md) |
| COR-213 | use-case | Pod runtime | Stop removes traffic, sends SIGTERM, waits 30 s, then SIGKILLs | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-213.md) |
| COR-214 | use-case | Registries | A registry login is chosen by image host and changing it touches nothing running | 🕓 PENDING | yes | new | n/a | none |
| COR-215 | use-case | Secrets | A new secret version rolls out exactly the apps that reference it | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-215.md) |
| COR-216 | use-case | Crons | Occurrences are fixed by the schedule and timezone, not by deploy time | 🕓 PENDING | yes | new | n/a | none |
| COR-217 | invariant | Crons | A run is pinned to its cron revision and image digest | 🕓 PENDING | yes | new | n/a | none |
| COR-218 | use-case | Events and webhooks | Webhook deliveries match event patterns and carry stable event IDs | 🕓 PENDING | yes | new | n/a | none |
| COR-219 | use-case | Migration and versioning | A 1.0.0 single-pod app migrates to one app with digest and data preserved | 🕓 PENDING | no | new | n/a | none |
| COR-301 | use-case | App autoscaling | Desired count is the highest rule recommendation within min and max | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-301.md) |
| COR-302 | use-case | App autoscaling | Custom metric sources and total aggregation count each pod once | 🕓 PENDING | yes | new | n/a | none |
| COR-303 | invariant | App autoscaling | A rule without fresh data never lets the app shrink | 🕓 PENDING | yes | new | n/a | none |
| COR-304 | use-case | Machines and capacity | Joined machines report measured resources and allocatable after the reservation | 🕓 PENDING | yes | new | n/a | none |
| COR-305 | use-case | Machines and capacity | Machine cloud fields and labels come from their documented sources | 🕓 PENDING | yes | new | n/a | none |
| COR-306 | invariant | Scheduling | Pods are placed only where CPU, memory, disk and architecture fit | 🕓 PENDING | yes | new | n/a | none |
| COR-307 | use-case | Scheduling | Pods of one app spread over machines and zones, then pack onto the fullest machine | 🕓 PENDING | yes | new | n/a | none |
| COR-308 | use-case | Machine autoscaling events | capacity.needed is emitted after capacity_grace with the right payload | 🕓 PENDING | yes | new | n/a | none |
| COR-309 | use-case | Machine autoscaling events | machine.idle is emitted once per idle episode after idle_after and the daemon takes no action | 🕓 PENDING | yes | new | n/a | none |
| COR-310 | invariant | Machine autoscaling events | machine.idle is only reported for sets that can be removed together | 🕓 PENDING | yes | new | n/a | none |
| COR-311 | use-case | Volumes | Volume data lives as long as its type says | 🕓 PENDING | yes | new | n/a | none |
| COR-312 | use-case | Volumes | Without a volume handler volumes are local and pinned, and each volume keeps its backing | 🕓 PENDING | yes | new | n/a | none |
| COR-313 | use-case | Volumes | A pod starts only after volumes.ready and an unanswered volume.create is re-emitted every 10 minutes | 🕓 PENDING | yes | new | n/a | none |
| COR-314 | invariant | Volumes | An external disk moves only after a confirmed detach and only within its zone | 🕓 PENDING | yes | new | n/a | none |
| COR-315 | use-case | Volumes | Volume growth resizes online | 🕓 PENDING | yes | new | n/a | none |
| COR-316 | use-case | Volumes | Removal keeps retained data and deletes the rest | 🕓 PENDING | yes | new | n/a | none |
| COR-317 | use-case | Handlers | Each matching event starts one run with the event in its environment | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/COR-317.md) |
| COR-318 | use-case | Handlers | Handler runs are visible and inert to the app's own pods | 🕓 PENDING | yes | new | n/a | none |
| COR-319 | use-case | Usage metering | Reserved usage equals placement-to-stop time, not readiness | 🕓 PENDING | yes | new | n/a | none |
| COR-320 | use-case | Usage metering | A label change starts a new row without restarting pods or changing past rows | 🕓 PENDING | yes | new | n/a | none |
| COR-321 | use-case | Usage metering | Volumes are charged for as long as they exist, including while the app is stopped | 🕓 PENDING | yes | new | n/a | none |
| COR-322 | use-case | Costs | Costs are computed on read from the current sheet and prices= is never persisted | 🕓 PENDING | yes | new | n/a | none |
| COR-323 | use-case | Costs | The first rule matching the row's machine labels prices it | 🕓 PENDING | yes | new | n/a | none |
| COR-324 | use-case | Costs | Each basis charges the quantities the plan says | 🕓 PENDING | yes | new | n/a | none |
| COR-325 | invariant | Costs | Idle capacity rows reconcile to machine capacity minus reservations | 🕓 PENDING | yes | new | n/a | none |
| COR-326 | use-case | AWS handler image | The AWS handler turns capacity, idle and volume events into the documented EC2, EBS and EFS calls | 🕓 PENDING | yes | new | n/a | none |

### Edge cases

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| EDGE-001 | use-case | Cluster bootstrap and enrolment | One-machine cluster needs no second machine | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-001.md) |
| EDGE-002 | use-case | Cluster bootstrap and enrolment | Two-machine cluster uses both machines | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-002.md) |
| EDGE-003 | invariant | Cluster bootstrap and enrolment | Init or join on enrolled machine refused | 🕓 PENDING | yes | unchanged | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-003.md) |
| EDGE-004 | invariant | Cluster bootstrap and enrolment | Exhausted pod CIDR refuses new joins | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-004.md) |
| EDGE-005 | invariant | Machine management | Leaving the only voter refused | 🕓 PENDING | yes | unchanged | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-005.md) |
| EDGE-006 | use-case | Machine management | Leaving the machine serving the request | 🕓 PENDING | yes | reworded | ⛔ BLOCKED | [1.0.0](evidence/edge_cases/EDGE-006.md) |
| EDGE-008 | invariant | Admin API | Out-of-range pagination parameters handled | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-008.md) |
| EDGE-009 | use-case | Admin API | page_token wins over cursor | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-009.md) |
| EDGE-010 | invariant | Deployments | Malformed declaration rejected whole | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-010.md) |
| EDGE-011 | invariant | Deployments | Names outside allowed alphabet or length refused | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-011.md) |
| EDGE-012 | invariant | Deployments | Dangling references refused | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-012.md) |
| EDGE-013 | invariant | Deployments | Conflicting declarations refused | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-013.md) |
| EDGE-014 | invariant | Deployments | Size limits enforced at the boundary | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-014.md) |
| EDGE-015 | use-case | Deployments | Empty collections equal omitted ones | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-015.md) |
| EDGE-017 | use-case | Deployments | Rollback to a missing revision | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-017.md) |
| EDGE-018 | use-case | App lifecycle | Zero pods and back | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-018.md) |
| EDGE-019 | use-case | App lifecycle | Removing an app with a running handler run | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-019.md) |
| EDGE-020 | use-case | Scheduling and placement | Pod larger than every machine accepted | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-020.md) |
| EDGE-022 | invariant | Scheduling and placement | Machine without free pod address ineligible | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/edge_cases/EDGE-022.md) |
| EDGE-024 | use-case | Storage and volumes | Unsatisfiable volume size change refused | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-024.md) |
| EDGE-025 | use-case | Authentication and authorization | Token with zero uses or past expiry refused | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/EDGE-025.md) |
| EDGE-026 | use-case | Crons | Cron run with retries 0 runs one attempt | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-026.md) |
| EDGE-027 | use-case | Crons | Cron run without timeout is never stopped | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-027.md) |
| EDGE-028 | use-case | Crons | Calendar edge schedules fire exactly once | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-028.md) |
| EDGE-030 | invariant | Backup and restore | Restore onto existing state refused | 🕓 PENDING | yes | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-030.md) |
| EDGE-031 | invariant | Backup and restore | Restore from a damaged backup refused | 🕓 PENDING | yes | unchanged | ⛔ BLOCKED | [1.0.0](evidence/edge_cases/EDGE-031.md) |
| EDGE-032 | use-case | Observability | Very long log lines delivered intact | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/EDGE-032.md) |
| EDGE-201 | invariant | Tokens and scopes | Join tokens default to 15 minutes and one use and are never unlimited | 🕓 PENDING | yes | new | n/a | none |
| EDGE-202 | use-case | Deploy semantics | Normalization decides what identical means | 🕓 PENDING | yes | new | n/a | none |
| EDGE-203 | invariant | Deploy semantics | A deploy that cannot be admitted commits nothing | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/edge_cases/EDGE-203.md) |
| EDGE-204 | invariant | Deploy semantics | Removal is refused while something depends on the resource | 🕓 PENDING | yes | new | n/a | none |
| EDGE-205 | use-case | Migration and versioning | Incompatible API and daemon versions refuse each other | 🕓 PENDING | yes | new | n/a | none |
| EDGE-206 | invariant | Migration and versioning | Multi-pod apps are never silently collapsed in migration | 🕓 PENDING | no | new | n/a | none |
| EDGE-301 | use-case | App autoscaling | Zero minimum needs an external total metric and other invalid policies are rejected | 🕓 PENDING | yes | new | n/a | none |
| EDGE-302 | invariant | Machines and capacity | Drain refuses machines holding local persistent volumes and is undone when unsafe | 🕓 PENDING | yes | new | n/a | none |
| EDGE-303 | invariant | Machines and capacity | Forced machine removal cannot bypass quorum | 🕓 PENDING | yes | new | n/a | none |
| EDGE-304 | invariant | Machine autoscaling events | Pods a new machine cannot fix are not counted and zones are reported separately | 🕓 PENDING | yes | new | n/a | none |
| EDGE-305 | invariant | Volumes | A disk that already has a filesystem is never formatted | 🕓 PENDING | yes | new | n/a | none |
| EDGE-306 | invariant | Handlers | Invalid handler declarations are rejected whole | 🕓 PENDING | yes | new | n/a | none |
| EDGE-307 | use-case | Usage metering | A settle that crosses 00:00 UTC is split at the boundary | 🕓 PENDING | yes | new | n/a | none |
| EDGE-308 | invariant | Costs | Price sheets need a default rule and costs without a sheet answer not found | 🕓 PENDING | yes | new | n/a | none |
| EDGE-309 | use-case | Costs | Money is exact decimals rounded once per returned row | 🕓 PENDING | no | new | n/a | none |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| FT-001 | invariant | Installation and daemon lifecycle | SIGKILL of the daemon stops no container | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-001.md) |
| FT-002 | liveness | Installation and daemon lifecycle | Daemon exits when its consensus core stops | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-002.md) |
| FT-003 | liveness | Consensus and replicated state | New leader serves after the leader fails | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-003.md) |
| FT-004 | invariant | Consensus and replicated state | Voter with a stopped core serves nothing | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/fault_tolerance/FT-004.md) |
| FT-005 | invariant | Consensus and replicated state | Voter with a full disk acknowledges nothing unpersisted | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-005.md) |
| FT-006 | invariant | Consensus and replicated state | Workloads on a voter never cost the leader | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-006.md) |
| FT-007 | liveness | Admin API | Requests without a leader are answered in time | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-007.md) |
| FT-008 | invariant | Admin API | Unavailable is never answered for a committed write | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-008.md) |
| FT-010 | liveness | Container runtime and images | Failed start is retried in place with backoff | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-010.md) |
| FT-011 | invariant | Container runtime and images | A bad image stays on its machine | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-011.md) |
| FT-012 | invariant | Container runtime and images | Registry outage spares images already present | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/FT-012.md) |
| FT-013 | invariant | Container runtime and images | Runtime outage is never read as no containers | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/FT-013.md) |
| FT-014 | invariant | Container runtime and images | A stalled image pull never blocks its machine | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/fault_tolerance/FT-014.md) |
| FT-015 | invariant | Machine reconciliation | Quorum loss stops no running instance | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-015.md) |
| FT-016 | liveness | Machine reconciliation | Exited container restarts without any voter | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-016.md) |
| FT-017 | invariant | Machine reconciliation | Full disk on a member stops nothing | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/fault_tolerance/FT-017.md) |
| FT-018 | invariant | Failure handling and rescheduling | Reallocation waits for the committed unreachable delay | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-018.md) |
| FT-019 | liveness | Failure handling and rescheduling | Stateless instances of a lost machine run elsewhere | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-019.md) |
| FT-022 | invariant | Failure handling and rescheduling | A partitioned copy is never a second owner | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-022.md) |
| FT-023 | invariant | Failure handling and rescheduling | A leader wall-clock step triggers nothing | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-023.md) |
| FT-024 | invariant | Service discovery | DNS answers from the cached view without voters | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-024.md) |
| FT-025 | invariant | Network policy | Policy enforcement holds without voters | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-025.md) |
| FT-026 | invariant | Ingress and routes | Routes keep answering without voters | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-026.md) |
| FT-027 | invariant | Ingress and routes | Surviving ingress machine keeps serving routes | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-027.md) |
| FT-028 | liveness | Ingress and routes | Route survives losing one backend machine | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-028.md) |
| FT-029 | invariant | Crons | Run attempt on an unreachable machine is never failed or retried | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/FT-029.md) |
| FT-030 | invariant | Crons | No double fire under leader change and drift | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-030.md) |
| FT-033 | liveness | Webhooks | Receiver outage delays events and loses none | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-033.md) |
| FT-034 | liveness | Webhooks | A poison event never blocks later events | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/FT-034.md) |
| FT-036 | use-case | Observability | Local status answers without a quorum | 🕓 PENDING | yes | unchanged | 🟢 PASS | [1.0.0](evidence/fault_tolerance/FT-036.md) |
| FT-201 | liveness | Credentials and connection | Operations continue after leader failover with no client topology | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/fault_tolerance/FT-201.md) |
| FT-202 | invariant | Rollouts and readiness | A failed rollout halts with old pods serving and no rollback | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/fault_tolerance/FT-202.md) |
| FT-203 | invariant | Pod runtime | Health failures never restart every pod of a multi-pod app at once | 🕓 PENDING | yes | new | n/a | none |
| FT-205 | invariant | Lifecycle | A client that disconnects does not interrupt convergence | 🕓 PENDING | yes | new | n/a | none |
| FT-301 | invariant | App autoscaling | Autoscale decisions are leader-only and cooldowns hold across leader changes | 🕓 PENDING | yes | new | n/a | none |
| FT-302 | invariant | Machine autoscaling events | Episodes, timing settings and silence without quorum hold across leader changes | 🕓 PENDING | yes | new | n/a | none |
| FT-303 | invariant | Volumes | A forced detach fences an unreachable host after 5 minutes and not before | 🕓 PENDING | yes | new | n/a | none |
| FT-304 | invariant | Volumes | A local volume on a failed host is never replaced with empty data | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/fault_tolerance/FT-304.md) |
| FT-305 | liveness | Handlers | Failed runs are retried with backoff from 1 s to 5 minutes while the event applies | 🕓 PENDING | yes | new | n/a | none |
| FT-306 | invariant | Usage replication | A leader failover loses no committed usage | 🕓 PENDING | yes | new | n/a | none |
| FT-307 | invariant | Usage replication | A killed worker loses at most one settle interval of used usage and no reserved usage | 🕓 PENDING | yes | new | n/a | none |

### Idempotency

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| IDM-001 | use-case | Installation and daemon lifecycle | nca install run twice changes nothing | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-001.md) |
| IDM-002 | invariant | Cluster bootstrap and enrolment | Join retry keeps one identity and charge | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-002.md) |
| IDM-003 | invariant | Machine management | Repeated machine state commands change nothing | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-003.md) |
| IDM-004 | invariant | Admin API | Same key and request replays stored response | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-004.md) |
| IDM-005 | invariant | Admin API | Reused key with another request refused | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-005.md) |
| IDM-006 | invariant | Admin API | Retry commits once across machines and failover | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-006.md) |
| IDM-009 | invariant | Machine reconciliation | Reconcile over unchanged view does nothing | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-009.md) |
| IDM-010 | invariant | Machine reconciliation | Repeated status report changes nothing | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-010.md) |
| IDM-011 | invariant | Crons | Repeated pause or resume loses no occurrence | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/idempotency/IDM-011.md) |
| IDM-201 | invariant | Deploy semantics | Identical effective deploy creates no revision and no rollout | 🕓 PENDING | yes | new | n/a | none |
| IDM-202 | invariant | Deploy semantics | A lost write response produces exactly one effect | 🕓 PENDING | yes | new | n/a | none |
| IDM-203 | invariant | Crons | Run commands are safe under retry | 🕓 PENDING | yes | new | n/a | none |
| IDM-204 | invariant | Tokens and scopes | Token issuance and revocation are safe to repeat | 🕓 PENDING | yes | new | n/a | none |
| IDM-301 | invariant | App autoscaling | Redeploys keep the autoscaled count and clamp it only into new bounds | 🕓 PENDING | yes | new | n/a | none |
| IDM-302 | invariant | Volumes | Handler answers are idempotent, superseded answers are ignored and failed marks the volume | 🕓 PENDING | yes | new | n/a | none |
| IDM-303 | invariant | Usage replication | Duplicate, retried and out-of-order worker reports never double count | 🕓 PENDING | yes | new | n/a | none |

### Performance

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PERF-001 | use-case | Installation and daemon lifecycle | Binary size and install footprint | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/performance/PERF-001.md) |
| PERF-002 | use-case | Installation and daemon lifecycle | Idle member memory and CPU versus agents | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-002.md) |
| PERF-003 | use-case | Installation and daemon lifecycle | Idle voter memory and CPU versus servers | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-003.md) |
| PERF-004 | use-case | Cluster bootstrap and enrolment | Time to init a cluster and join machines | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/performance/PERF-004.md) |
| PERF-005 | use-case | Membership and failure detection | Crash suspicion time versus Nomad and Swarm | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-005.md) |
| PERF-006 | use-case | Membership and failure detection | Idle membership traffic per machine | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-006.md) |
| PERF-007 | use-case | Consensus and replicated state | Leader failover gap seen by a client | 🕓 PENDING | no | unchanged | 🔴 FAIL | [1.0.0](evidence/performance/PERF-007.md) |
| PERF-008 | use-case | Admin API | Admin API read and write latency | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/performance/PERF-008.md) |
| PERF-009 | use-case | Admin API | Mixed mutation load on a small cluster | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-009.md) |
| PERF-010 | use-case | Blueprint management | SDK deploy round trip from a laptop | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/performance/PERF-010.md) |
| PERF-011 | use-case | App and pod lifecycle | Pod startup latency with a cached image | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/performance/PERF-011.md) |
| PERF-012 | use-case | App and pod lifecycle | Scale from 1 to 50 replicas | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-012.md) |
| PERF-013 | use-case | Scheduling and placement | Placement throughput against the k3s scheduler | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/performance/PERF-013.md) |
| PERF-014 | use-case | Rolling updates | Rolling update duration for six replicas | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-014.md) |
| PERF-015 | use-case | Failure handling and rescheduling | Lost machine's stateless instances serve elsewhere | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-015.md) |
| PERF-016 | use-case | Pod networking | Overlay throughput and latency versus host | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-016.md) |
| PERF-017 | use-case | Service discovery | Pod DNS lookup latency | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/performance/PERF-017.md) |
| PERF-018 | use-case | Ingress and routes | Ingress overhead against the proxy alone | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-018.md) |
| PERF-019 | use-case | Ingress and routes | Route serves a new image after update | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-019.md) |
| PERF-020 | use-case | Crons | Manual cron run start latency versus k3s and Nomad | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-020.md) |
| PERF-021 | use-case | Crons | Cron firing delay with twenty crons | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-021.md) |
| PERF-022 | use-case | Webhooks | Event to webhook delivery latency | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-022.md) |
| PERF-023 | use-case | App autoscaling | Autoscaler reaction to a CPU spike | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/performance/PERF-023.md) |
| PERF-024 | use-case | Backup and restore | Backup and restore time for a fixed state | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/performance/PERF-024.md) |

### Recovery

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| REC-001 | invariant | Installation and daemon lifecycle | Daemon restart adopts containers and restarts none | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-001.md) |
| REC-002 | invariant | Installation and daemon lifecycle | Binary replaced in place keeps workloads and state | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-002.md) |
| REC-003 | liveness | Cluster bootstrap and enrolment | Crashed joiner completes its enrolment | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-003.md) |
| REC-004 | liveness | Membership and failure detection | Healed machine becomes eligible again | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-004.md) |
| REC-005 | invariant | Consensus and replicated state | No acknowledged write is lost | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-005.md) |
| REC-006 | invariant | Consensus and replicated state | Crash mid-apply leaves an entry boundary | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-006.md) |
| REC-007 | liveness | Consensus and replicated state | Lagging standby catches up within a minute | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-007.md) |
| REC-008 | liveness | Machine management | Removed machine cleans up and stops on return | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-008.md) |
| REC-009 | liveness | Machine management | Drain resumes after a daemon restart | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-009.md) |
| REC-010 | use-case | Machine management | Forced removal removes a never-joined record | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-010.md) |
| REC-011 | liveness | Scheduling and placement | Pending instance runs once faults stop | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-011.md) |
| REC-012 | liveness | Rolling updates | Rolling update resumes after a leader change | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-012.md) |
| REC-013 | liveness | Container runtime and images | Runtime restart brings every instance back once | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-013.md) |
| REC-014 | invariant | Machine reconciliation | Crash between start and record leaves no duplicate | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-014.md) |
| REC-015 | liveness | Machine reconciliation | Reboot starts stateless instances from the cache | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-015.md) |
| REC-016 | invariant | Machine reconciliation | Stateful starts only after a voter confirms | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-016.md) |
| REC-017 | liveness | Machine reconciliation | View digest mismatch heals with a full view | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-017.md) |
| REC-018 | liveness | Failure handling and rescheduling | Stale copy is removed after a partition heals | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-018.md) |
| REC-019 | liveness | Ingress and routes | Lost ingress proxy is reconfigured and serves | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-019.md) |
| REC-020 | invariant | Storage and volumes | Volume data survives restarts on its home machine | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/recovery/REC-020.md) |
| REC-021 | liveness | Crons | Recorded occurrence starts once after leader crash | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-021.md) |
| REC-024 | liveness | Webhooks | Webhook resumes from the committed cursor after leader loss | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/recovery/REC-024.md) |
| REC-025 | liveness | Webhooks | Daemon webhook resumes after its daemon restarts | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-025.md) |
| REC-026 | use-case | Backup and restore | Backup then restore reproduces control state | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-026.md) |
| REC-027 | liveness | Backup and restore | Restore after quorum loss runs workloads again | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/recovery/REC-027.md) |
| REC-028 | invariant | Backup and restore | Restored cluster fences remnants of the old one | 🕓 PENDING | yes | reworded | ⛔ BLOCKED | [1.0.0](evidence/recovery/REC-028.md) |
| REC-201 | invariant | Crons | Occurrences missed in an outage are skipped and the cron is not left paused | 🕓 PENDING | yes | new | n/a | none |
| REC-202 | invariant | Events and webhooks | Watch resumes from its cursor with no silent gap | 🕓 PENDING | yes | new | n/a | none |
| REC-301 | invariant | Usage replication | Every controller holds the same usage rows, including late joiners and restored clusters | 🕓 PENDING | yes | new | n/a | none |

### Resource management

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| RES-001 | invariant | Installation and daemon lifecycle | Daemon footprint does not grow under churn | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-001.md) |
| RES-002 | invariant | Consensus and replicated state | Replicated log compacted so voter disk stays bounded | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-002.md) |
| RES-004 | invariant | Machine management | Leave and uninstall leave no network residue | 🕓 PENDING | yes | reworded | 🔴 FAIL | [1.0.0](evidence/resource_management/RES-004.md) |
| RES-005 | invariant | Admin API | Idempotency keys expire after 24 hours | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-005.md) |
| RES-006 | invariant | App and pod lifecycle | No leaked reservation after any release path | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-006.md) |
| RES-007 | liveness | App and pod lifecycle | App delete leaves no network orphans | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/resource_management/RES-007.md) |
| RES-009 | invariant | Scheduling and placement | Reservations never exceed allocatable even from stale leaders | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-009.md) |
| RES-010 | invariant | Scheduling and placement | CPU requests rounded up to whole millicores | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/resource_management/RES-010.md) |
| RES-012 | use-case | Container runtime and images | Memory limit enforced and kill reported | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/resource_management/RES-012.md) |
| RES-013 | use-case | Container runtime and images | CPU use throttled to its limit | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-013.md) |
| RES-014 | invariant | Container runtime and images | Unused images and stopped containers are collected | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-014.md) |
| RES-015 | invariant | Container runtime and images | Container log storage is capped per container | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-015.md) |
| RES-016 | invariant | Machine reconciliation | No physical overcommit from stale copies on rejoin | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-016.md) |
| RES-017 | invariant | Pod networking | Address blocks and instance addresses never collide | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-017.md) |
| RES-018 | invariant | Storage and volumes | Retained volumes stay reported as retained while their data remains | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/resource_management/RES-018.md) |
| RES-019 | invariant | Crons | Cron run logs bounded in size and age | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/resource_management/RES-019.md) |
| RES-020 | invariant | Events | Event log trimmed never past webhook cursors | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/resource_management/RES-020.md) |
| RES-201 | invariant | Tokens and scopes | Unconfirmed tokens are deleted after 5 minutes | 🕓 PENDING | no | new | n/a | none |
| RES-202 | invariant | Rollouts and readiness | A rollout with no room waits and takes no capacity away | 🕓 PENDING | yes | new | n/a | none |
| RES-203 | liveness | Pod runtime | Memory pressure kills the largest overshoot first and spares pods within reservation | 🕓 PENDING | no | new | n/a | none |
| RES-301 | invariant | Machines and capacity | Allocated and available track pods and local volumes, and a smaller host evicts nothing | 🕓 PENDING | yes | new | n/a | none |
| RES-302 | invariant | Machine autoscaling events | One capacity.needed per shortage episode plus the three documented re-emits | 🕓 PENDING | yes | new | n/a | none |
| RES-303 | invariant | Handlers | Handler room is reserved on every controller so a run starts on a full cluster | 🕓 PENDING | yes | new | n/a | none |
| RES-304 | liveness | Usage metering | Usage rows older than the retention are deleted on every controller | 🕓 PENDING | no | new | n/a | none |

### Scalability

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| SCA-001 | invariant | Membership and failure detection | Membership traffic per probe bounded at any size | 🕓 PENDING | no | unchanged | 🔴 FAIL | [1.0.0](evidence/scalability/SCA-001.md) |
| SCA-002 | liveness | Membership and failure detection | Crash detected everywhere within logarithmic periods | 🕓 PENDING | no | unchanged | 🔴 FAIL | [1.0.0](evidence/scalability/SCA-002.md) |
| SCA-003 | invariant | Membership and failure detection | No false removal at 2000 members under loss | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-003.md) |
| SCA-004 | invariant | Membership and failure detection | Join member-list pull bounded | 🕓 PENDING | no | unchanged | 🔴 FAIL | [1.0.0](evidence/scalability/SCA-004.md) |
| SCA-005 | invariant | Consensus and replicated state | Plain members hold no replicated log | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-005.md) |
| SCA-006 | invariant | Consensus and replicated state | State store and backup grow linearly | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-006.md) |
| SCA-007 | use-case | Admin API | Admin API p99 under 1 s at size | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/scalability/SCA-007.md) |
| SCA-008 | invariant | Admin API | Lists paginate at size without gaps or repeats | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-008.md) |
| SCA-009 | invariant | App deployment | Small-change commit latency independent of totals | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-009.md) |
| SCA-010 | liveness | Scheduling and placement | 5000 instances placed within 60 s | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-010.md) |
| SCA-011 | invariant | Scheduling and placement | Scheduler and capacity passes linear in size | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-011.md) |
| SCA-012 | invariant | Scheduling and placement | No invariant broken at size under churn | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-012.md) |
| SCA-013 | liveness | Machine reconciliation | Observed state converges within 60 s at size | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-013.md) |
| SCA-014 | invariant | Machine reconciliation | Machine view bounded by what its pods reach | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-014.md) |
| SCA-015 | invariant | Machine reconciliation | Member connections bounded whatever the cluster size | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-015.md) |
| SCA-016 | invariant | Pod networking | Overlay entries follow reachable peers only | 🕓 PENDING | no | reworded | 🕓 PENDING | [1.0.0](evidence/scalability/SCA-016.md) |
| SCA-017 | invariant | Events | Large event backlog streams in bounded memory | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/scalability/SCA-017.md) |

### Security

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| SEC-001 | invariant | Installation and daemon lifecycle | Host exposes only documented ports | 🕓 PENDING | no | reworded | 🕓 PENDING | [1.0.0](evidence/security/SEC-001.md) |
| SEC-002 | invariant | Cluster bootstrap and enrolment | No enrolment without a valid join token | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/security/SEC-002.md) |
| SEC-003 | invariant | Cluster bootstrap and enrolment | Revoked join token rejects retries | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-003.md) |
| SEC-004 | invariant | Cluster bootstrap and enrolment | Joiner pins the cluster CA fingerprint | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-004.md) |
| SEC-005 | invariant | Cluster bootstrap and enrolment | Workers receive no cluster signing or decryption authority | 🕓 PENDING | yes | reworded | 🕓 PENDING | [1.0.0](evidence/security/SEC-005.md) |
| SEC-006 | invariant | Membership and failure detection | Unauthenticated or replayed gossip changes nothing | 🕓 PENDING | no | unchanged | 🕓 PENDING | [1.0.0](evidence/security/SEC-006.md) |
| SEC-007 | invariant | Admin API | Cluster port speaks only TLS 1.2 or later | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-007.md) |
| SEC-008 | invariant | Admin API | Unauthenticated floods never starve consensus | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-008.md) |
| SEC-009 | invariant | Admin API | Idempotency keys never cross tokens | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-009.md) |
| SEC-010 | invariant | CLI | Remote CLI verifies the cluster CA | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-010.md) |
| SEC-011 | invariant | Container runtime and images | Pod containers get no host privileges | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-011.md) |
| SEC-012 | invariant | Container runtime and images | Pod process count is capped | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-012.md) |
| SEC-013 | invariant | Pod networking | Pod traffic origin is bound to an authorized source | 🕓 PENDING | no | unchanged | 🕓 PENDING | [1.0.0](evidence/security/SEC-013.md) |
| SEC-014 | invariant | Pod networking | Pods cannot reach host-local services | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-014.md) |
| SEC-015 | invariant | Pod networking | Pods cannot reach machine overlay and gossip listeners | 🕓 PENDING | no | unchanged | 🕓 PENDING | [1.0.0](evidence/security/SEC-015.md) |
| SEC-017 | invariant | Network policy | Reused pod address inherits no old allow rule | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-017.md) |
| SEC-018 | liveness | Network policy | Deleted Connection stops its traffic within 5 s | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-018.md) |
| SEC-019 | invariant | Network policy | Policy changes never admit a denied flow | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-019.md) |
| SEC-020 | invariant | Network policy | Foreign host firewall rules left intact | 🕓 PENDING | no | unchanged | ⛔ BLOCKED | [1.0.0](evidence/security/SEC-020.md) |
| SEC-022 | invariant | Secrets | Secret values never pass through arguments | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-022.md) |
| SEC-023 | use-case | Secrets | Removing a secret removes its value | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-023.md) |
| SEC-024 | use-case | Secrets | Secret reaches containers as named variable | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-024.md) |
| SEC-026 | invariant | Secrets | No plaintext credentials at rest | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-026.md) |
| SEC-028 | invariant | Authentication and authorization | Requests without a valid token are refused | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-028.md) |
| SEC-029 | liveness | Authentication and authorization | Token revocation applies within 5 s | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-029.md) |
| SEC-032 | invariant | Authentication and authorization | Token secrets are stored only as hashes, in every store and retry record | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-032.md) |
| SEC-035 | invariant | Authentication and authorization | Local socket enforces machine-local authority | 🕓 PENDING | no | unchanged | 🕓 PENDING | [1.0.0](evidence/security/SEC-035.md) |
| SEC-036 | invariant | Authentication and authorization | Peer RPC verifies identity and checks its role | 🕓 PENDING | no | unchanged | 🕓 PENDING | [1.0.0](evidence/security/SEC-036.md) |
| SEC-037 | use-case | Authentication and authorization | Issued certificates pass strict X.509 verification | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-037.md) |
| SEC-038 | invariant | Authentication and authorization | Cluster certificates never lapse in service | 🕓 PENDING | no | unchanged | 🔴 FAIL | [1.0.0](evidence/security/SEC-038.md) |
| SEC-039 | invariant | Webhooks | Webhook deliveries are signed and verifiable | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-039.md) |
| SEC-040 | invariant | Webhooks | Webhook URLs cannot target daemon endpoints | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-040.md) |
| SEC-041 | invariant | Backup and restore | Backup is admin-only and created 0600 | 🕓 PENDING | no | reworded | 🕓 PENDING | [1.0.0](evidence/security/SEC-041.md) |
| SEC-042 | invariant | Observability | Security actions leave an audit trail | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/security/SEC-042.md) |
| SEC-043 | invariant | Observability | Repeated authentication failures are reported | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-043.md) |
| SEC-044 | invariant | Pod networking | Cross-host workload traffic uses authenticated encryption | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/security/SEC-044.md) |
| SEC-045 | invariant | Pod networking | Loss of an authorized tunnel fails closed | 🕓 PENDING | no | unchanged | 🟢 PASS | [1.0.0](evidence/security/SEC-045.md) |
| SEC-046 | invariant | Secrets | Workers can decrypt only assigned secret versions | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/security/SEC-046.md) |
| SEC-047 | liveness | Authentication and authorization | Worker revocation has a bounded enforcement window | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-047.md) |
| SEC-048 | invariant | Backup and restore | Restoring state cannot reactivate retired trust | 🕓 PENDING | no | unchanged | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/SEC-048.md) |
| SEC-201 | invariant | Credentials and connection | Every controller presents a certificate for the admin host name from the key's CA | 🕓 PENDING | yes | new | n/a | none |
| SEC-202 | invariant | Tokens and scopes | Read and join keys cannot exceed their scope | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/security/SEC-202.md) |
| SEC-203 | invariant | Tokens and scopes | Infrastructure key is limited to machines and volumes | 🕓 PENDING | yes | new | n/a | none |
| SEC-204 | invariant | Tokens and scopes | Secrets and keys never appear in outputs | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/security/SEC-204.md) |
| SEC-205 | invariant | Connections and DNS | Cross-app reachability equals the deployed connections | 🕓 PENDING | yes | new | n/a | none |
| SEC-301 | invariant | Machine autoscaling events | Event payloads and deliveries never carry join tokens or keys | 🕓 PENDING | yes | new | n/a | none |
| SEC-302 | invariant | Handlers | A run's API key is scoped by event type and dies with the run | 🕓 PENDING | yes | new | n/a | none |
| SEC-303 | invariant | Handlers | Only handler pods reach cloud metadata and app pods get no daemon credentials | 🕓 PENDING | yes | new | n/a | none |

## 5. Failed guarantees

None: nothing has been verified on the 1.1.0 build yet.

## 6. Open guarantees

All 411 guarantees are open and PENDING. Each needs evidence on the 1.1.0 build, reproducible on the laptop (in-process multi-node tests, live runs on three to five Docker machines, a fake cloud API). 141 of them block the public beta.

## 7. Acceptance

| Requirement | Satisfied |
| --- | --- |
| Every current rubric record has been reviewed | NO |
| Every guarantee has passed | NO |

**Final verdict:** NOT ACCEPTED
