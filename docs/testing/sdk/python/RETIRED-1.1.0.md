# Records retired for 1.1.0: Python SDK (`nabedra_container_apps`)

11 records of the 1.0.0 rubric no longer exist in the 1.1.0 rubric. Their evidence files, assets and helpers were deleted with them. "Successor" is the record that now states the guarantee (a retired blocker passes its blocker status to its successor); "none" means the feature leaves the 1.1.0 interface and nothing replaces the record. The 1.0.0 result is the verdict the record had on the 1.0.0 build.

## Feature leaves the 1.1.0 interface

| ID | Name | Reason | Successor | 1.0.0 result |
| --- | --- | --- | --- | --- |
| PYCOR-002 | wait_for connects once the cluster answers | `wait_for` leaves: a `Cluster` connects with one URL and one key | none | 🟢 PASS |
| PYCOR-003 | Profiles save and load round trip | profiles leave the SDK | none | 🟢 PASS |
| PYCOR-009 | plan sends no write | plan and diff leave with the blueprint; `Deployment.changes` replaces them | none (PYCOR-010) | 🟢 PASS |
| PYCOR-015 | Image references and resolve in Python | images are plain OCI reference strings; resolution is the daemon's | none (PYCOR-036) | 🟢 PASS |
| PYCOR-022 | The SDK keeps no state of its own | the SDK-side state it guarded (profiles and saved credentials) leaves with them | none | 🟡 PARTIAL_PASS |
| PYEDGE-002 | Missing or damaged profiles raise SDK errors | profiles leave the SDK | none | 🟢 PASS |
| PYEDGE-003 | save_profile never destroys a damaged file | profiles leave the SDK | none | 🟢 PASS |
| PYEDGE-006 | Blueprints near the 4 MiB body limit | there is no blueprint document any more; a body limit for batch deploys is a daemon rule the plan does not state | none | 🟢 PASS |
| PYSEC-002 | Credentials travel only over TLS | `Credentials` leave; the client trusts the CA in its key and refuses `http://` | PYSEC-001, PYEDGE-013 | 🟡 PARTIAL_PASS |
| PYSEC-005 | Profile files are owner-only | profile files leave the SDK | none | 🟡 PARTIAL_PASS |
| PYSEC-007 | Registry passwords must be secret references | registry passwords are given to `registries.set`, not referenced as secrets | none (PYSEC-006) | 🟡 PARTIAL_PASS |
