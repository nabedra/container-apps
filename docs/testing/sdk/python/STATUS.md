# Correctness Review: Python SDK (`nabedra_container_apps`), 1.1.0 public beta

| Metadata | Value |
| --- | --- |
| Repository | nabedra/container-apps |
| Rubric base commit | `1679cde` (this file is regenerated with the rubric consolidation, see the branch head) |
| Branch | `rubrics/1.1.0` |
| Product code reviewed | tree `01d8c6e` of `release/1.1.0`: the launch-set records only (see section 4 and [LAUNCH-SET-1.1.0.md](../../LAUNCH-SET-1.1.0.md)) |
| Review | Launch-set evidence pass, 2026-12-11 |
| Verdict | NOT ACCEPTED |

## 1. Summary

| Guarantees | 🟢 PASS | 🔴 FAIL | 🕓 PENDING | ⛔ BLOCKED | 🟡 PARTIAL_PASS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| **75** | **7** | **0** | **67** | **0** | **1** |

Verified for 1.1.0 so far: the 8 launch-set records of this file (tree `01d8c6e` of `release/1.1.0`). Every other record is PENDING: the 1.0.0 verdicts describe the 1.0.0 code and are kept only as information in the column "1.0.0 result".

By type: 40 use-case, 32 invariant, 3 liveness.

Rubric provenance against the 1.0.0 rubrics of `release/1.1.0`: 1 unchanged, 50 reworded or narrowed, 24 new; 11 retired (see [RETIRED-1.1.0.md](RETIRED-1.1.0.md)).

Beta blockers: 53 of 75 records (the lists are in [BETA-BLOCKERS.md](../../BETA-BLOCKERS.md)).

1.0.0 results of the records that existed before: ⛔ BLOCKED 3, 🔴 FAIL 1, 🟡 PARTIAL_PASS 18, 🟢 PASS 29.

## 2. Functional coverage

| Functionality | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Connection and API compatibility | 1 | 0 | 0 | 1 | 0 | 0 |
| Errors | 4 | 1 | 0 | 3 | 0 | 0 |
| Packaging and compatibility | 7 | 1 | 0 | 6 | 0 | 0 |
| Connection and credentials | 17 | 3 | 0 | 14 | 0 | 0 |
| Blueprint and specs | 9 | 0 | 0 | 8 | 0 | 1 |
| Deployments | 10 | 2 | 0 | 8 | 0 | 0 |
| Resource collections | 8 | 0 | 0 | 8 | 0 | 0 |
| Workload logs | 3 | 0 | 0 | 3 | 0 | 0 |
| Events and watches | 4 | 0 | 0 | 4 | 0 | 0 |
| Crons | 1 | 0 | 0 | 1 | 0 | 0 |
| Webhooks and events | 2 | 0 | 0 | 2 | 0 | 0 |
| Handlers | 1 | 0 | 0 | 1 | 0 | 0 |
| Usage and costs | 3 | 0 | 0 | 3 | 0 | 0 |
| Tokens | 1 | 0 | 0 | 1 | 0 | 0 |
| Autoscaling | 1 | 0 | 0 | 1 | 0 | 0 |
| Waits | 1 | 0 | 0 | 1 | 0 | 0 |
| Lifecycle | 1 | 0 | 0 | 1 | 0 | 0 |
| Secrets | 1 | 0 | 0 | 1 | 0 | 0 |
| **Total** | **75** | **7** | **0** | **67** | **0** | **1** |

## 3. Rubric coverage

| Rubric | Total | Pass | Fail | Pending | Blocked | Partial pass |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Compatibility](rubrics/compatibility.csv) | 8 | 0 | 0 | 8 | 0 | 0 |
| [Correctness](rubrics/correctness.csv) | 35 | 0 | 0 | 35 | 0 | 0 |
| [Edge cases](rubrics/edge_cases.csv) | 11 | 0 | 0 | 11 | 0 | 0 |
| [Fault tolerance](rubrics/fault_tolerance.csv) | 13 | 0 | 0 | 13 | 0 | 0 |
| [Security](rubrics/security.csv) | 8 | 0 | 0 | 8 | 0 | 0 |
| **Total** | **75** | **0** | **0** | **75** | **0** | **0** |

## 4. Guarantee status

Rubric change is the change against the 1.0.0 rubric of `release/1.1.0` (unchanged, reworded, new). "Blocker" marks the records that block the 1.1.0 public beta. The 1.0.0 evidence link is kept for records that had evidence; it proves nothing about 1.1.0.


### Compatibility

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PYCMP-001 | use-case | Connection and API compatibility | SDK and daemon API versions must match | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/compatibility/PYCMP-001.md) |
| PYCMP-002 | invariant | Errors | Each API error code maps to one class | 🟢 PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/compatibility/PYCMP-002.md) |
| PYCMP-003 | invariant | Errors | Exception hierarchy as the plan draws it | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/compatibility/PYCMP-003.md) |
| PYCMP-004 | invariant | Packaging and compatibility | Standard library only proven in isolation | 🕓 PENDING | yes | reworded | ⛔ BLOCKED | [1.0.0](evidence/compatibility/PYCMP-004.md) |
| PYCMP-005 | use-case | Packaging and compatibility | Python 3.11 to 3.14 are each exercised | 🕓 PENDING | yes | unchanged | 🟢 PASS | [1.0.0](evidence/compatibility/PYCMP-005.md) |
| PYCMP-006 | use-case | Packaging and compatibility | Linux macOS and Windows clients | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/compatibility/PYCMP-006.md) |
| PYCMP-007 | use-case | Packaging and compatibility | Typed package passes a strict type check | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/compatibility/PYCMP-007.md) |
| PYCMP-008 | use-case | Packaging and compatibility | Wheel and sdist install and import | 🟢 PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/compatibility/PYCMP-008.md) |

### Correctness

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PYCOR-001 | use-case | Connection and credentials | Any reachable trusted controller serves every call | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-001.md) |
| PYCOR-004 | invariant | Connection and credentials | One Cluster is safe to share between threads | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-004.md) |
| PYCOR-005 | use-case | Blueprint and specs | Every spec class round trips through to_dict and from_dict | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-005.md) |
| PYCOR-006 | use-case | Blueprint and specs | Local validation agrees with the server | 🟡 PARTIAL_PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/correctness/PYCOR-006.md) |
| PYCOR-007 | invariant | Blueprint and specs | Specs are independent local values | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-007.md) |
| PYCOR-008 | use-case | Blueprint and specs | Units and strings pass through unconverted | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-008.md) |
| PYCOR-010 | use-case | Deployments | deploy returns the committed deployment | 🟢 PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/correctness/PYCOR-010.md) |
| PYCOR-011 | use-case | Deployments | History and rollback per app from Python | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-011.md) |
| PYCOR-012 | use-case | Resource collections | The public surface is exactly the plan's | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-012.md) |
| PYCOR-013 | use-case | Resource collections | list hides pagination and returns real lists | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-013.md) |
| PYCOR-014 | invariant | Resource collections | Returned values are detached read-only snapshots | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-014.md) |
| PYCOR-016 | use-case | Resource collections | Each method makes one call to its route | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-016.md) |
| PYCOR-017 | use-case | Resource collections | Returned objects carry the answer's values | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-017.md) |
| PYCOR-018 | invariant | Deployments | Runtime operations never overwrite declarations | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-018.md) |
| PYCOR-019 | use-case | Workload logs | Logs yield one record per line | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-019.md) |
| PYCOR-020 | use-case | Events and watches | Watch yields events after its cursor | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/correctness/PYCOR-020.md) |
| PYCOR-021 | use-case | Crons | Cron and run calls return run snapshots | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-021.md) |
| PYCOR-023 | use-case | Packaging and compatibility | The package root exports exactly the new interface | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/correctness/PYCOR-023.md) |
| PYCOR-024 | use-case | Connection and credentials | One URL and one nca_v1 key are enough to connect | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/PYCOR-024.md) |
| PYCOR-025 | use-case | Blueprint and specs | App, Route, Volume and Secret reject invalid declarations locally | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-026 | use-case | Blueprint and specs | PodSpec, Handler and Cron reject invalid declarations locally | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-027 | use-case | Blueprint and specs | Autoscale, Metric, Connection, Webhook and PriceSheet reject invalid declarations locally | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-028 | use-case | Webhooks and events | webhook.verify returns the Event of a genuine delivery | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-029 | use-case | Handlers | from_env builds the Event and the Cluster of a handler pod | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-030 | use-case | Usage and costs | usage.costs returns exact decimals | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-031 | invariant | Usage and costs | prices= never persists a sheet | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-032 | use-case | Tokens | Issued tokens are confirmed only after their value arrived | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-033 | invariant | Errors | Unsupported features raise UnavailableError and are never ignored | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-034 | invariant | Deployments | status and wait_ready follow the committed generation | 🟢 PASS | yes | new | n/a | [1.1.0](evidence/correctness/PYCOR-034.md) |
| PYCOR-035 | invariant | Deployments | An identical deploy is a no-op | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-036 | invariant | Deployments | Image tags are pinned at deploy and move only on refresh | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-037 | invariant | Deployments | Deploy only upserts and remove deletes only what it names | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-038 | invariant | Deployments | A rejected batch commits nothing | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-039 | use-case | Autoscaling | App autoscaling declared through the SDK | 🕓 PENDING | yes | new | n/a | none |
| PYCOR-040 | use-case | Usage and costs | usage.query returns exact integer rows | 🕓 PENDING | yes | new | n/a | none |

### Edge cases

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PYEDGE-001 | use-case | Connection and credentials | Calls after close fail without I/O | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/PYEDGE-001.md) |
| PYEDGE-004 | use-case | Blueprint and specs | Invalid call arguments raise ValidationError before any request | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/PYEDGE-004.md) |
| PYEDGE-005 | invariant | Deployments | A stale expected_revision raises ConflictError | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/PYEDGE-005.md) |
| PYEDGE-007 | use-case | Blueprint and specs | Unicode values reach the API unchanged | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/PYEDGE-007.md) |
| PYEDGE-008 | use-case | Resource collections | Empty lists and page boundaries | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/PYEDGE-008.md) |
| PYEDGE-009 | use-case | Resource collections | Missing names raise NotFoundError | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/PYEDGE-009.md) |
| PYEDGE-010 | use-case | Resource collections | Unknown response fields are tolerated | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/edge_cases/PYEDGE-010.md) |
| PYEDGE-011 | use-case | Workload logs | Long log streams in bounded memory | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/PYEDGE-011.md) |
| PYEDGE-012 | use-case | Events and watches | Unknown event types are delivered | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/edge_cases/PYEDGE-012.md) |
| PYEDGE-013 | use-case | Connection and credentials | Endpoint strings are parsed and refused by fixed rules | 🕓 PENDING | yes | new | n/a | none |
| PYEDGE-014 | use-case | Connection and credentials | Construction is lazy and the context manager closes | 🕓 PENDING | no | new | n/a | none |

### Fault tolerance

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PYFT-001 | liveness | Connection and credentials | Leader loss needs no client reconfiguration | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/PYFT-001.md) |
| PYFT-002 | invariant | Connection and credentials | Every call ends within its timeout | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/PYFT-002.md) |
| PYFT-003 | invariant | Connection and credentials | Resends of a write keep its key | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-003.md) |
| PYFT-004 | invariant | Connection and credentials | Writes are resent only when safe | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-004.md) |
| PYFT-005 | use-case | Connection and credentials | A closed idle connection is replaced unseen | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-005.md) |
| PYFT-006 | invariant | Connection and credentials | A cut response never hangs or passes | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/PYFT-006.md) |
| PYFT-007 | liveness | Waits | Waits end at their timeout | 🕓 PENDING | no | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/fault_tolerance/PYFT-007.md) |
| PYFT-008 | invariant | Workload logs | Streams end only on a clean close and are released when the caller leaves | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-008.md) |
| PYFT-009 | invariant | Events and watches | Watch reconnects with no gap or repeat | 🕓 PENDING | no | reworded | ⛔ BLOCKED | [1.0.0](evidence/fault_tolerance/PYFT-009.md) |
| PYFT-010 | invariant | Events and watches | Watch raises CursorExpiredError on a trimmed cursor | 🕓 PENDING | no | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-010.md) |
| PYFT-011 | invariant | Errors | Error class follows what is known about the write | 🕓 PENDING | yes | reworded | 🟢 PASS | [1.0.0](evidence/fault_tolerance/PYFT-011.md) |
| PYFT-012 | liveness | Lifecycle | Closing the client never interrupts convergence | 🕓 PENDING | yes | new | n/a | none |
| PYFT-013 | invariant | Deployments | A lost response yields one effect and the original result | 🕓 PENDING | yes | new | n/a | none |

### Security

| ID | Type | Functionality | Name | Status | Blocker | Rubric change | 1.0.0 result | 1.0.0 evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| PYSEC-001 | invariant | Connection and credentials | TLS is verified against the key's CA and the endpoint's name, with no fallback | 🟢 PASS | yes | reworded | 🟢 PASS | [1.1.0](evidence/security/PYSEC-001.md) |
| PYSEC-003 | invariant | Connection and credentials | No redirect leaves the configured endpoint | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/PYSEC-003.md) |
| PYSEC-004 | invariant | Connection and credentials | API keys and token values never leak into text | 🟢 PASS | yes | reworded | 🟡 PARTIAL_PASS | [1.1.0](evidence/security/PYSEC-004.md) |
| PYSEC-006 | invariant | Secrets | Secret and registry values are never retained | 🕓 PENDING | yes | reworded | 🟡 PARTIAL_PASS | [1.0.0](evidence/security/PYSEC-006.md) |
| PYSEC-008 | invariant | Packaging and compatibility | Import performs no I/O or side effect | 🕓 PENDING | no | reworded | 🔴 FAIL | [1.0.0](evidence/security/PYSEC-008.md) |
| PYSEC-009 | invariant | Connection and credentials | The cluster that answers must be the key's cluster | 🕓 PENDING | yes | new | n/a | none |
| PYSEC-010 | invariant | Connection and credentials | Keys of lesser scope cannot do what their scope forbids | 🕓 PENDING | yes | new | n/a | none |
| PYSEC-011 | invariant | Webhooks and events | webhook.verify rejects forged, altered and stale deliveries | 🕓 PENDING | yes | new | n/a | none |

## 5. Failed guarantees

None: nothing has been verified on the 1.1.0 build yet.

## 6. Open guarantees

All 75 guarantees are open and PENDING. Each needs evidence on the 1.1.0 build, reproducible on the laptop (in-process multi-node tests, live runs on three to five Docker machines, a fake cloud API). 53 of them block the public beta.

## 7. Acceptance

| Requirement | Satisfied |
| --- | --- |
| Every current rubric record has been reviewed | NO |
| Every guarantee has passed | NO |

**Final verdict:** NOT ACCEPTED
