# Status

| Record | Type | Name | Status | Note |
|---|---|---|---|---|
| VAWS-001 | use-case | Machines come and go on real AWS, as configured | PENDING | Not run |
| VAWS-002 | invariant | A refusal is told, and costs nothing | PENDING | Not run |
| VAWS-003 | use-case | Disks are made, follow the app, grow and go | PENDING | Not run |
| VAWS-004 | liveness | The helper updates with the cluster | FAIL | [Attempt 2](evidence/aws/VAWS-004.md) failed the mixed-version check |
| VAWS-005 | use-case | Your own logic beside the helpers | FAIL | Custom disk app missed readiness. [Attempt 1](evidence/aws/VAWS-005.md) |
