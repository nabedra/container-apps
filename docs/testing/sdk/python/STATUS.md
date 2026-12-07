# Correctness Review: Python SDK (`nabedra_container_apps`)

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
| **62** | **34** | **3** | **0** | **3** | **22** |

Evidence reviewed for 62 of 62 guarantees.
By type: 35 use-case, 25 invariant, 2 liveness.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Connection and credentials | 19 | 11 | 0 | 0 | 0 | 8 |
| Errors | 3 | 3 | 0 | 0 | 0 | 0 |
| Packaging and compatibility | 8 | 4 | 1 | 0 | 2 | 1 |
| Blueprint and specs | 13 | 8 | 1 | 0 | 0 | 4 |
| Resource collections | 7 | 2 | 0 | 0 | 0 | 5 |
| Workload handles | 7 | 4 | 0 | 0 | 0 | 3 |
| Events and watches | 4 | 2 | 0 | 0 | 1 | 1 |
| Jobs and crons | 1 | 0 | 1 | 0 | 0 | 0 |
| **Total** | **62** | **34** | **3** | **0** | **3** | **22** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Compatibility](rubrics/compatibility.csv) | 8 | 6 | 0 | 0 | 2 | 0 |
| [Correctness](rubrics/correctness.csv) | 23 | 14 | 2 | 0 | 0 | 7 |
| [Edge cases](rubrics/edge_cases.csv) | 12 | 7 | 0 | 0 | 0 | 5 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 11 | 6 | 0 | 0 | 1 | 4 |
| [Security](rubrics/security.csv) | 8 | 1 | 1 | 0 | 0 | 6 |
| **Total** | **62** | **34** | **3** | **0** | **3** | **22** |

## 4. Guarantee triage

The status labels below classify the former UNVERIFIED rows. They are triage dispositions, not final rubric verdicts: PARTIAL_PASS records a positive subset only, BLOCKED records an inconclusive or obstructed full check, and PENDING means no attempt is recorded. PASS and FAIL remain the existing evidence-backed rubric verdicts. The original observation, current verdict, and trace remain in the [execution ledger](../../EXECUTION-LEDGER.csv); each triaged row is also listed in the [unverified triage catalog](../../UNVERIFIED-TRIAGE.csv).


Historical design evidence remains linked where implementation evidence is pending. Evidence for a guarantee is stored under its rubric category.

### Compatibility

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYCMP-001 | use-case | Connection and credentials | SDK and daemon major versions must match | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-001.md#code-and-performance-review) |
| PYCMP-002 | invariant | Errors | Each API error code maps to one class | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-002.md#code-and-performance-review) |
| PYCMP-003 | invariant | Errors | Exception hierarchy as the reference draws it | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-003.md#code-and-performance-review) |
| PYCMP-004 | invariant | Packaging and compatibility | Standard library only proven in isolation | ⛔ BLOCKED | [Code and performance review](evidence/compatibility/PYCMP-004.md#code-and-performance-review) |
| PYCMP-005 | use-case | Packaging and compatibility | Python 3.11 to 3.14 are each exercised | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-005.md#code-and-performance-review) |
| PYCMP-006 | use-case | Packaging and compatibility | Linux macOS and Windows clients | ⛔ BLOCKED | [Code and performance review](evidence/compatibility/PYCMP-006.md#code-and-performance-review) |
| PYCMP-007 | use-case | Packaging and compatibility | Typed package passes a strict type check | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-007.md#code-and-performance-review) |
| PYCMP-008 | use-case | Packaging and compatibility | Wheel and sdist install and import | 🟢 PASS | [Code and performance review](evidence/compatibility/PYCMP-008.md#code-and-performance-review) |

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYCOR-001 | use-case | Connection and credentials | Connect needs one reachable endpoint | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-001.md#code-and-performance-review) |
| PYCOR-002 | use-case | Connection and credentials | wait_for connects once the cluster answers | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-002.md#code-and-performance-review) |
| PYCOR-003 | use-case | Connection and credentials | Profiles save and load round trip | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-003.md#code-and-performance-review) |
| PYCOR-004 | invariant | Connection and credentials | One Cluster is safe to share between threads | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-004.md#code-and-performance-review) |
| PYCOR-005 | use-case | Blueprint and specs | Blueprint JSON round trip in the SDK | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-005.md#code-and-performance-review) |
| PYCOR-006 | use-case | Blueprint and specs | validate agrees with the server | 🔴 FAIL | [Code and performance review](evidence/correctness/PYCOR-006.md#code-and-performance-review) |
| PYCOR-007 | invariant | Blueprint and specs | Specs are local plain dataclasses | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-007.md#code-and-performance-review) |
| PYCOR-008 | use-case | Blueprint and specs | Units pass through unconverted | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-008.md#code-and-performance-review) |
| PYCOR-009 | use-case | Blueprint and specs | plan sends no write | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-009.md#code-and-performance-review) |
| PYCOR-010 | use-case | Blueprint and specs | apply returns the committed revision | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-010.md#code-and-performance-review) |
| PYCOR-011 | use-case | Blueprint and specs | History diff and rollback from Python | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-011.md#code-and-performance-review) |
| PYCOR-012 | use-case | Resource collections | Every collection offers its reference methods | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-012.md#code-and-performance-review) |
| PYCOR-013 | use-case | Resource collections | list pages lazily | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-013.md#code-and-performance-review) |
| PYCOR-014 | invariant | Resource collections | Status objects are read-only snapshots | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-014.md#code-and-performance-review) |
| PYCOR-015 | use-case | Resource collections | Image references and resolve in Python | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-015.md#code-and-performance-review) |
| PYCOR-016 | use-case | Workload handles | Each method makes one call to its route | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-016.md#code-and-performance-review) |
| PYCOR-017 | use-case | Workload handles | Returned objects carry the answer's values | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-017.md#code-and-performance-review) |
| PYCOR-018 | invariant | Workload handles | Scale and update send only their change | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-018.md#code-and-performance-review) |
| PYCOR-019 | use-case | Workload handles | Instance logs yield the stream's lines | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-019.md#code-and-performance-review) |
| PYCOR-020 | use-case | Events and watches | Watch yields events after its cursor | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-020.md#code-and-performance-review) |
| PYCOR-021 | use-case | Jobs and crons | Job and cron calls return run handles | 🔴 FAIL | [Code and performance review](evidence/correctness/PYCOR-021.md#code-and-performance-review) |
| PYCOR-022 | invariant | Packaging and compatibility | The SDK keeps no state of its own | 🟡 PARTIAL_PASS | [Code and performance review](evidence/correctness/PYCOR-022.md#code-and-performance-review) |
| PYCOR-023 | use-case | Packaging and compatibility | Every public name imports from the root | 🟢 PASS | [Code and performance review](evidence/correctness/PYCOR-023.md#code-and-performance-review) |

### Edge cases

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYEDGE-001 | use-case | Connection and credentials | Calls after disconnect fail without I/O | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/PYEDGE-001.md#code-and-performance-review) |
| PYEDGE-002 | use-case | Connection and credentials | Missing or damaged profiles raise SDK errors | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-002.md#code-and-performance-review) |
| PYEDGE-003 | invariant | Connection and credentials | save_profile never destroys a damaged file | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-003.md#code-and-performance-review) |
| PYEDGE-004 | use-case | Blueprint and specs | Invalid input raises ValidationError locally first | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/PYEDGE-004.md#code-and-performance-review) |
| PYEDGE-005 | invariant | Blueprint and specs | Stale expected_revision raises ConflictError | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-005.md#code-and-performance-review) |
| PYEDGE-006 | use-case | Blueprint and specs | Blueprints near the 4 MiB body limit | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-006.md#code-and-performance-review) |
| PYEDGE-007 | use-case | Blueprint and specs | Unicode values reach the API unchanged | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-007.md#code-and-performance-review) |
| PYEDGE-008 | use-case | Resource collections | Empty lists and page boundaries | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/PYEDGE-008.md#code-and-performance-review) |
| PYEDGE-009 | use-case | Resource collections | Missing names raise NotFoundError | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/PYEDGE-009.md#code-and-performance-review) |
| PYEDGE-010 | use-case | Resource collections | Unknown response fields are tolerated | 🟡 PARTIAL_PASS | [Code and performance review](evidence/edge_cases/PYEDGE-010.md#code-and-performance-review) |
| PYEDGE-011 | use-case | Workload handles | Long log streams in bounded memory | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-011.md#code-and-performance-review) |
| PYEDGE-012 | use-case | Events and watches | Unknown event types are delivered | 🟢 PASS | [Code and performance review](evidence/edge_cases/PYEDGE-012.md#code-and-performance-review) |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYFT-001 | liveness | Connection and credentials | Failover when an endpoint fails mid-session | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/PYFT-001.md#code-and-performance-review) |
| PYFT-002 | invariant | Connection and credentials | Every call ends within its timeout | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/PYFT-002.md#code-and-performance-review) |
| PYFT-003 | invariant | Connection and credentials | Resends of a write keep its key | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-003.md#code-and-performance-review) |
| PYFT-004 | invariant | Connection and credentials | Writes are resent only when safe | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-004.md#code-and-performance-review) |
| PYFT-005 | use-case | Connection and credentials | A closed idle connection is replaced unseen | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-005.md#code-and-performance-review) |
| PYFT-006 | invariant | Connection and credentials | A cut response never hangs or passes | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/PYFT-006.md#code-and-performance-review) |
| PYFT-007 | liveness | Workload handles | Waits end at their timeout | 🟡 PARTIAL_PASS | [Code and performance review](evidence/fault_tolerance/PYFT-007.md#code-and-performance-review) |
| PYFT-008 | use-case | Workload handles | Log follow ends only on a clean close | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-008.md#code-and-performance-review) |
| PYFT-009 | invariant | Events and watches | Watch reconnects with no gap or repeat | ⛔ BLOCKED | [Code and performance review](evidence/fault_tolerance/PYFT-009.md#code-and-performance-review) |
| PYFT-010 | invariant | Events and watches | Watch raises on a trimmed cursor | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-010.md#code-and-performance-review) |
| PYFT-011 | invariant | Errors | Error class follows what is known | 🟢 PASS | [Code and performance review](evidence/fault_tolerance/PYFT-011.md#code-and-performance-review) |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| PYSEC-001 | invariant | Connection and credentials | TLS always verified against the cluster CA | 🟢 PASS | [Code and performance review](evidence/security/PYSEC-001.md#code-and-performance-review) |
| PYSEC-002 | invariant | Connection and credentials | Credentials travel only over TLS | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-002.md#code-and-performance-review) |
| PYSEC-003 | invariant | Connection and credentials | No redirect leaves the configured endpoints | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-003.md#code-and-performance-review) |
| PYSEC-004 | invariant | Connection and credentials | Bearer token never leaks into text | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-004.md#code-and-performance-review) |
| PYSEC-005 | invariant | Connection and credentials | Profile files are owner-only | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-005.md#code-and-performance-review) |
| PYSEC-006 | invariant | Blueprint and specs | Secrets are references without values | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-006.md#code-and-performance-review) |
| PYSEC-007 | invariant | Blueprint and specs | Registry passwords must be secret references | 🟡 PARTIAL_PASS | [Code and performance review](evidence/security/PYSEC-007.md#code-and-performance-review) |
| PYSEC-008 | invariant | Packaging and compatibility | Import performs no I/O or side effect | 🔴 FAIL | [Code and performance review](evidence/security/PYSEC-008.md#code-and-performance-review) |

## 5. Failed guarantees

- PYCOR-006 validate agrees with the server. [Code and performance review](evidence/correctness/PYCOR-006.md#code-and-performance-review)
- PYCOR-021 Job and cron calls return run handles. [Code and performance review](evidence/correctness/PYCOR-021.md#code-and-performance-review)
- PYSEC-008 Import performs no I/O or side effect. [Code and performance review](evidence/security/PYSEC-008.md#code-and-performance-review)

## 6. Unverified guarantees

25 guarantees remain unverified. Each reviewed guarantee's evidence file lists its outstanding criteria.

## 7. Acceptance

| Requirement | Satisfied |
| --- | --- |
| Every rubric record has been reviewed | YES |
| Every guarantee has passed | NO |

**Final verdict:** NOT ACCEPTED
