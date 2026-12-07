# Correctness Review: Python SDK (`nabedra_container_apps`)

| Metadata | Value |
| --- | --- |
| Repository | nabedra/container-apps |
| Commit | 28d5d937bc7835dc6e989b950e683a616f86b275 |
| Branch | review/system-code-performance |
| Review | Code and performance |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🟠 UNVERIFIED |
| ---: | ---: | ---: | ---: |
| 62 | 3 | 5 | 54 |

Evidence reviewed for 62 of 62 guarantees.
By type: 35 use-case, 25 invariant, 2 liveness.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Unverified |
| --- | ---: | ---: | ---: | ---: |
| Connection and credentials | 19 | 1 | 0 | 18 |
| Errors | 3 | 0 | 1 | 2 |
| Packaging and compatibility | 8 | 0 | 1 | 7 |
| Blueprint and specs | 13 | 0 | 0 | 13 |
| Resource collections | 7 | 1 | 1 | 5 |
| Workload handles | 7 | 0 | 2 | 5 |
| Events and watches | 4 | 1 | 0 | 3 |
| Jobs and crons | 1 | 0 | 0 | 1 |
| **Total** | **62** | **3** | **5** | **54** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Unverified |
| --- | ---: | ---: | ---: | ---: |
| [Compatibility](rubrics/compatibility.csv) | 8 | 1 | 2 | 5 |
| [Correctness](rubrics/correctness.csv) | 23 | 1 | 2 | 20 |
| [Edge cases](rubrics/edge_cases.csv) | 12 | 1 | 0 | 11 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 11 | 0 | 1 | 10 |
| [Security](rubrics/security.csv) | 8 | 0 | 0 | 8 |
| **Total** | **62** | **3** | **5** | **54** |

## 4. Guarantee status

Historical design evidence remains linked where implementation evidence is pending. Evidence for a guarantee is stored under its rubric category.

### Compatibility

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYCMP-001 | use-case | Connection and credentials | SDK and daemon major versions must match | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-001.md#code-and-performance-review) |
| PYCMP-002 | invariant | Errors | Each API error code maps to one class | 🟠 UNVERIFIED | [Code and performance review](evidence/compatibility/PYCMP-002.md#code-and-performance-review) |
| PYCMP-003 | invariant | Errors | Exception hierarchy as the reference draws it | 🔴 FAIL | [Code and performance review](evidence/compatibility/PYCMP-003.md#code-and-performance-review) |
| PYCMP-004 | invariant | Packaging and compatibility | Standard library only proven in isolation | 🟠 UNVERIFIED | [Code and performance review](evidence/compatibility/PYCMP-004.md#code-and-performance-review) |
| PYCMP-005 | use-case | Packaging and compatibility | Python 3.11 to 3.14 are each exercised | 🟠 UNVERIFIED | [Code and performance review](evidence/compatibility/PYCMP-005.md#code-and-performance-review) |
| PYCMP-006 | use-case | Packaging and compatibility | Linux macOS and Windows clients | 🟠 UNVERIFIED | [Code and performance review](evidence/compatibility/PYCMP-006.md#code-and-performance-review) |
| PYCMP-007 | use-case | Packaging and compatibility | Typed package passes a strict type check | 🔴 FAIL | [Code and performance review](evidence/compatibility/PYCMP-007.md#code-and-performance-review) |
| PYCMP-008 | use-case | Packaging and compatibility | Wheel and sdist install and import | 🟠 UNVERIFIED | [Code and performance review](evidence/compatibility/PYCMP-008.md#code-and-performance-review) |

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYCOR-001 | use-case | Connection and credentials | Connect needs one reachable endpoint | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-001.md#code-and-performance-review) |
| PYCOR-002 | use-case | Connection and credentials | wait_for connects once the cluster answers | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-002.md#code-and-performance-review) |
| PYCOR-003 | use-case | Connection and credentials | Profiles save and load round trip | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-003.md#code-and-performance-review) |
| PYCOR-004 | invariant | Connection and credentials | One Cluster is safe to share between threads | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-004.md#code-and-performance-review) |
| PYCOR-005 | use-case | Blueprint and specs | Blueprint JSON round trip in the SDK | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-005.md#code-and-performance-review) |
| PYCOR-006 | use-case | Blueprint and specs | validate agrees with the server | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-006.md#code-and-performance-review) |
| PYCOR-007 | invariant | Blueprint and specs | Specs are local plain dataclasses | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-007.md#code-and-performance-review) |
| PYCOR-008 | use-case | Blueprint and specs | Units pass through unconverted | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-008.md#code-and-performance-review) |
| PYCOR-009 | use-case | Blueprint and specs | plan sends no write | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-009.md#code-and-performance-review) |
| PYCOR-010 | use-case | Blueprint and specs | apply returns the committed revision | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-010.md#code-and-performance-review) |
| PYCOR-011 | use-case | Blueprint and specs | History diff and rollback from Python | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-011.md#code-and-performance-review) |
| PYCOR-012 | use-case | Resource collections | Every collection offers its reference methods | 🔴 FAIL | [Code and performance review](evidence/correctness/PYCOR-012.md#code-and-performance-review) |
| PYCOR-013 | use-case | Resource collections | list pages lazily | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-013.md#code-and-performance-review) |
| PYCOR-014 | invariant | Resource collections | Status objects are read-only snapshots | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-014.md#code-and-performance-review) |
| PYCOR-015 | use-case | Resource collections | Image references and resolve in Python | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-015.md#code-and-performance-review) |
| PYCOR-016 | use-case | Workload handles | Each method makes one call to its route | 🔴 FAIL | [Code and performance review](evidence/correctness/PYCOR-016.md#code-and-performance-review) |
| PYCOR-017 | use-case | Workload handles | Returned objects carry the answer's values | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-017.md#code-and-performance-review) |
| PYCOR-018 | invariant | Workload handles | Scale and update send only their change | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-018.md#code-and-performance-review) |
| PYCOR-019 | use-case | Workload handles | Instance logs yield the stream's lines | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-019.md#code-and-performance-review) |
| PYCOR-020 | use-case | Events and watches | Watch yields events after its cursor | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-020.md#code-and-performance-review) |
| PYCOR-021 | use-case | Jobs and crons | Job and cron calls return run handles | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-021.md#code-and-performance-review) |
| PYCOR-022 | invariant | Packaging and compatibility | The SDK keeps no state of its own | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-022.md#code-and-performance-review) |
| PYCOR-023 | use-case | Packaging and compatibility | Every public name imports from the root | 🟠 UNVERIFIED | [Code and performance review](evidence/correctness/PYCOR-023.md#code-and-performance-review) |

### Edge cases

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYEDGE-001 | use-case | Connection and credentials | Calls after disconnect fail without I/O | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-001.md#code-and-performance-review) |
| PYEDGE-002 | use-case | Connection and credentials | Missing or damaged profiles raise SDK errors | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-002.md#code-and-performance-review) |
| PYEDGE-003 | invariant | Connection and credentials | save_profile never destroys a damaged file | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-003.md#code-and-performance-review) |
| PYEDGE-004 | use-case | Blueprint and specs | Invalid input raises ValidationError locally first | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-004.md#code-and-performance-review) |
| PYEDGE-005 | invariant | Blueprint and specs | Stale expected_revision raises ConflictError | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-005.md#code-and-performance-review) |
| PYEDGE-006 | use-case | Blueprint and specs | Blueprints near the 4 MiB body limit | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-006.md#code-and-performance-review) |
| PYEDGE-007 | use-case | Blueprint and specs | Unicode values reach the API unchanged | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-007.md#code-and-performance-review) |
| PYEDGE-008 | use-case | Resource collections | Empty lists and page boundaries | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-008.md#code-and-performance-review) |
| PYEDGE-009 | use-case | Resource collections | Missing names raise NotFoundError | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-009.md#code-and-performance-review) |
| PYEDGE-010 | use-case | Resource collections | Unknown response fields are tolerated | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-010.md#code-and-performance-review) |
| PYEDGE-011 | use-case | Workload handles | Long log streams in bounded memory | 🟠 UNVERIFIED | [Code and performance review](evidence/edge_cases/PYEDGE-011.md#code-and-performance-review) |
| PYEDGE-012 | use-case | Events and watches | Unknown event types are delivered | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-012.md#code-and-performance-review) |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYFT-001 | liveness | Connection and credentials | Failover when an endpoint fails mid-session | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-001.md#code-and-performance-review) |
| PYFT-002 | invariant | Connection and credentials | Every call ends within its timeout | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-002.md#code-and-performance-review) |
| PYFT-003 | invariant | Connection and credentials | Resends of a write keep its key | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-003.md#code-and-performance-review) |
| PYFT-004 | invariant | Connection and credentials | Writes are resent only when safe | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-004.md#code-and-performance-review) |
| PYFT-005 | use-case | Connection and credentials | A closed idle connection is replaced unseen | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-005.md#code-and-performance-review) |
| PYFT-006 | invariant | Connection and credentials | A cut response never hangs or passes | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-006.md#code-and-performance-review) |
| PYFT-007 | liveness | Workload handles | Waits end at their timeout | 🔴 FAIL | [Code and performance review](evidence/fault_tolerance/PYFT-007.md#code-and-performance-review) |
| PYFT-008 | use-case | Workload handles | Log follow ends only on a clean close | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-008.md#code-and-performance-review) |
| PYFT-009 | invariant | Events and watches | Watch reconnects with no gap or repeat | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-009.md#code-and-performance-review) |
| PYFT-010 | invariant | Events and watches | Watch raises on a trimmed cursor | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-010.md#code-and-performance-review) |
| PYFT-011 | invariant | Errors | Error class follows what is known | 🟠 UNVERIFIED | [Code and performance review](evidence/fault_tolerance/PYFT-011.md#code-and-performance-review) |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYSEC-001 | invariant | Connection and credentials | TLS always verified against the cluster CA | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-001.md#code-and-performance-review) |
| PYSEC-002 | invariant | Connection and credentials | Credentials travel only over TLS | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-002.md#code-and-performance-review) |
| PYSEC-003 | invariant | Connection and credentials | No redirect leaves the configured endpoints | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-003.md#code-and-performance-review) |
| PYSEC-004 | invariant | Connection and credentials | Bearer token never leaks into text | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-004.md#code-and-performance-review) |
| PYSEC-005 | invariant | Connection and credentials | Profile files are owner-only | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-005.md#code-and-performance-review) |
| PYSEC-006 | invariant | Blueprint and specs | Secrets are references without values | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-006.md#code-and-performance-review) |
| PYSEC-007 | invariant | Blueprint and specs | Registry passwords must be secret references | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-007.md#code-and-performance-review) |
| PYSEC-008 | invariant | Packaging and compatibility | Import performs no I/O or side effect | 🟠 UNVERIFIED | [Code and performance review](evidence/security/PYSEC-008.md#code-and-performance-review) |

## 5. Failed guarantees

- PYCMP-003 Exception hierarchy as the reference draws it. [Code and performance review](evidence/compatibility/PYCMP-003.md#code-and-performance-review)
- PYCMP-007 Typed package passes a strict type check. [Code and performance review](evidence/compatibility/PYCMP-007.md#code-and-performance-review)
- PYCOR-012 Every collection offers its reference methods. [Code and performance review](evidence/correctness/PYCOR-012.md#code-and-performance-review)
- PYCOR-016 Each method makes one call to its route. [Code and performance review](evidence/correctness/PYCOR-016.md#code-and-performance-review)
- PYFT-007 Waits end at their timeout. [Code and performance review](evidence/fault_tolerance/PYFT-007.md#code-and-performance-review)

## 6. Unverified guarantees

54 guarantees remain unverified. Each reviewed guarantee's evidence file lists its outstanding criteria.

## 7. Acceptance

| Requirement | Satisfied |
| --- | --- |
| Every rubric record has been reviewed | YES |
| Every guarantee has passed | NO |

**Final verdict:** NOT ACCEPTED
