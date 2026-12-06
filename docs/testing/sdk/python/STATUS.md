# Correctness Review: Python SDK (`nabedra_container_apps`)

| Metadata | Value |
|---|---|
| Repository | nabedra/container-apps |
| Commit | 446bc924e7d5782ffbd127256f3cc50ed5e3f14a (PR2 design evidence) |
| Branch | review/system-design-pr2 |
| Reviewed at | 2026-12-06, design review |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🟠 UNVERIFIED |
|---:|---:|---:|---:|
| 62 | 0 | 0 | 62 |

By type: 35 use-case, 25 invariant, 2 liveness.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Unverified |
|---|---:|---:|---:|---:|
| Connection and credentials | 19 | 0 | 0 | 19 |
| Blueprint and specs | 13 | 0 | 0 | 13 |
| Resource collections | 7 | 0 | 0 | 7 |
| Workload handles | 7 | 0 | 0 | 7 |
| Events and watches | 4 | 0 | 0 | 4 |
| Jobs and crons | 1 | 0 | 0 | 1 |
| Errors | 3 | 0 | 0 | 3 |
| Packaging and compatibility | 8 | 0 | 0 | 8 |
| **Total** | **62** | **0** | **0** | **62** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Unverified |
|---|---:|---:|---:|---:|
| [Correctness](rubrics/correctness.csv) | 23 | 0 | 0 | 23 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 11 | 0 | 0 | 11 |
| [Security](rubrics/security.csv) | 8 | 0 | 0 | 8 |
| [Edge cases](rubrics/edge_cases.csv) | 12 | 0 | 0 | 12 |
| [Compatibility](rubrics/compatibility.csv) | 8 | 0 | 0 | 8 |
| **Total** | **62** | **0** | **0** | **62** |

## 4. Guarantee status

Evidence for a guarantee goes in `evidence/<rubric>/<ID>.md`. None exists yet.

### Correctness

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PYCOR-001 | use-case | Connection and credentials | Connect needs one reachable endpoint | 🟠 UNVERIFIED | none |
| PYCOR-002 | use-case | Connection and credentials | wait_for connects once the cluster answers | 🟠 UNVERIFIED | none |
| PYCOR-003 | use-case | Connection and credentials | Profiles save and load round trip | 🟠 UNVERIFIED | none |
| PYCOR-004 | invariant | Connection and credentials | One Cluster is safe to share between threads | 🟠 UNVERIFIED | none |
| PYCOR-005 | use-case | Blueprint and specs | Blueprint JSON round trip in the SDK | 🟠 UNVERIFIED | none |
| PYCOR-006 | use-case | Blueprint and specs | validate agrees with the server | 🟠 UNVERIFIED | none |
| PYCOR-007 | invariant | Blueprint and specs | Specs are local plain dataclasses | 🟠 UNVERIFIED | none |
| PYCOR-008 | use-case | Blueprint and specs | Units pass through unconverted | 🟠 UNVERIFIED | none |
| PYCOR-009 | use-case | Blueprint and specs | plan sends no write | 🟠 UNVERIFIED | [Design review](evidence/correctness/PYCOR-009.md) |
| PYCOR-010 | use-case | Blueprint and specs | apply returns the committed revision | 🟠 UNVERIFIED | [Design review](evidence/correctness/PYCOR-010.md) |
| PYCOR-011 | use-case | Blueprint and specs | History diff and rollback from Python | 🟠 UNVERIFIED | none |
| PYCOR-012 | use-case | Resource collections | Every collection offers its reference methods | 🟠 UNVERIFIED | none |
| PYCOR-013 | use-case | Resource collections | list pages lazily | 🟠 UNVERIFIED | none |
| PYCOR-014 | invariant | Resource collections | Status objects are read-only snapshots | 🟠 UNVERIFIED | none |
| PYCOR-015 | use-case | Resource collections | Image references and resolve in Python | 🟠 UNVERIFIED | none |
| PYCOR-016 | use-case | Workload handles | Each method makes one call to its route | 🟠 UNVERIFIED | none |
| PYCOR-017 | use-case | Workload handles | Returned objects carry the answer's values | 🟠 UNVERIFIED | none |
| PYCOR-018 | invariant | Workload handles | Scale and update send only their change | 🟠 UNVERIFIED | [Design review](evidence/correctness/PYCOR-018.md) |
| PYCOR-019 | use-case | Workload handles | Instance logs yield the stream's lines | 🟠 UNVERIFIED | none |
| PYCOR-020 | use-case | Events and watches | Watch yields events after its cursor | 🟠 UNVERIFIED | none |
| PYCOR-021 | use-case | Jobs and crons | Job and cron calls return run handles | 🟠 UNVERIFIED | none |
| PYCOR-022 | invariant | Packaging and compatibility | The SDK keeps no state of its own | 🟠 UNVERIFIED | none |
| PYCOR-023 | use-case | Packaging and compatibility | Every public name imports from the root | 🟠 UNVERIFIED | none |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PYFT-001 | liveness | Connection and credentials | Failover when an endpoint fails mid-session | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-001.md) |
| PYFT-002 | invariant | Connection and credentials | Every call ends within its timeout | 🟠 UNVERIFIED | none |
| PYFT-003 | invariant | Connection and credentials | Resends of a write keep its key | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-003.md) |
| PYFT-004 | invariant | Connection and credentials | Writes are resent only when safe | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-004.md) |
| PYFT-005 | use-case | Connection and credentials | A closed idle connection is replaced unseen | 🟠 UNVERIFIED | none |
| PYFT-006 | invariant | Connection and credentials | A cut response never hangs or passes | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-006.md) |
| PYFT-007 | liveness | Workload handles | Waits end at their timeout | 🟠 UNVERIFIED | none |
| PYFT-008 | use-case | Workload handles | Log follow ends only on a clean close | 🟠 UNVERIFIED | none |
| PYFT-009 | invariant | Events and watches | Watch reconnects with no gap or repeat | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-009.md) |
| PYFT-010 | invariant | Events and watches | Watch raises on a trimmed cursor | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-010.md) |
| PYFT-011 | invariant | Errors | Error class follows what is known | 🟠 UNVERIFIED | [Design review](evidence/fault_tolerance/PYFT-011.md) |

### Security

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PYSEC-001 | invariant | Connection and credentials | TLS always verified against the cluster CA | 🟠 UNVERIFIED | none |
| PYSEC-002 | invariant | Connection and credentials | Credentials travel only over TLS | 🟠 UNVERIFIED | none |
| PYSEC-003 | invariant | Connection and credentials | No redirect leaves the configured endpoints | 🟠 UNVERIFIED | none |
| PYSEC-004 | invariant | Connection and credentials | Bearer token never leaks into text | 🟠 UNVERIFIED | none |
| PYSEC-005 | invariant | Connection and credentials | Profile files are owner-only | 🟠 UNVERIFIED | none |
| PYSEC-006 | invariant | Blueprint and specs | Secrets are references without values | 🟠 UNVERIFIED | none |
| PYSEC-007 | invariant | Blueprint and specs | Registry passwords must be secret references | 🟠 UNVERIFIED | none |
| PYSEC-008 | invariant | Packaging and compatibility | Import performs no I/O or side effect | 🟠 UNVERIFIED | none |

### Edge cases

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PYEDGE-001 | use-case | Connection and credentials | Calls after disconnect fail without I/O | 🟠 UNVERIFIED | none |
| PYEDGE-002 | use-case | Connection and credentials | Missing or damaged profiles raise SDK errors | 🟠 UNVERIFIED | none |
| PYEDGE-003 | invariant | Connection and credentials | save_profile never destroys a damaged file | 🟠 UNVERIFIED | none |
| PYEDGE-004 | use-case | Blueprint and specs | Invalid input raises ValidationError locally first | 🟠 UNVERIFIED | none |
| PYEDGE-005 | invariant | Blueprint and specs | Stale expected_revision raises ConflictError | 🟠 UNVERIFIED | [Design review](evidence/edge_cases/PYEDGE-005.md) |
| PYEDGE-006 | use-case | Blueprint and specs | Blueprints near the 4 MiB body limit | 🟠 UNVERIFIED | none |
| PYEDGE-007 | use-case | Blueprint and specs | Unicode values reach the API unchanged | 🟠 UNVERIFIED | none |
| PYEDGE-008 | use-case | Resource collections | Empty lists and page boundaries | 🟠 UNVERIFIED | none |
| PYEDGE-009 | use-case | Resource collections | Missing names raise NotFoundError | 🟠 UNVERIFIED | none |
| PYEDGE-010 | use-case | Resource collections | Unknown response fields are tolerated | 🟠 UNVERIFIED | none |
| PYEDGE-011 | use-case | Workload handles | Long log streams in bounded memory | 🟠 UNVERIFIED | none |
| PYEDGE-012 | use-case | Events and watches | Unknown event types are delivered | 🟠 UNVERIFIED | none |

### Compatibility

| ID | Type | Functionality | Name | Status | Evidence |
|---|---|---|---|---|---|
| PYCMP-001 | use-case | Connection and credentials | SDK and daemon major versions must match | 🟠 UNVERIFIED | none |
| PYCMP-002 | invariant | Errors | Each API error code maps to one class | 🟠 UNVERIFIED | none |
| PYCMP-003 | invariant | Errors | Exception hierarchy as the reference draws it | 🟠 UNVERIFIED | none |
| PYCMP-004 | invariant | Packaging and compatibility | Standard library only proven in isolation | 🟠 UNVERIFIED | none |
| PYCMP-005 | use-case | Packaging and compatibility | Python 3.11 to 3.14 are each exercised | 🟠 UNVERIFIED | none |
| PYCMP-006 | use-case | Packaging and compatibility | Linux macOS and Windows clients | 🟠 UNVERIFIED | none |
| PYCMP-007 | use-case | Packaging and compatibility | Typed package passes a strict type check | 🟠 UNVERIFIED | none |
| PYCMP-008 | use-case | Packaging and compatibility | Wheel and sdist install and import | 🟠 UNVERIFIED | none |

## 5. Failed guarantees

No decisive SDK design or implementation failures recorded in this review.

## 6. Unverified guarantees

62 records in section 4 are UNVERIFIED. See the [design scope](DESIGN-SCOPE.md) and each rubric for its missing evidence.

## 7. Acceptance

| Requirement | Satisfied |
|---|---|
| Every rubric has been evaluated | NO |
| Every guarantee has passed | NO |
| All mandatory evidence exists | NO |
| All evidence matches the reviewed commit and rubric versions | NO |

**Final verdict:** NOT ACCEPTED
