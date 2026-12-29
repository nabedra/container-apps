# Status

| Record | Type | Name | Status | Note |
|---|---|---|---|---|
| VAWS-001 | use-case | Machines come and go on real AWS, as configured | PASS | [Attempt 3](evidence/aws/VAWS-001.md#attempt-3): one worker joined in 45 s and exactly one instance started. Criteria 2–9 and the control passed in earlier attempts. |
| VAWS-002 | invariant | A refusal is told, and costs nothing | PASS | [Attempt 3](evidence/aws/VAWS-002.md#attempt-3--pass): case 5 worker terminated itself in 524 s with controller off from 5 s; all other criteria observed. |
| VAWS-003 | use-case | Disks are made, follow the app, grow and go | PASS | [Final focused AWS attempt and earlier observations](evidence/aws/VAWS-003.md). (2) and (5) passed again on 1.2.12 |
| VAWS-004 | liveness | The helper updates with the cluster | PASS | [Attempt 3](evidence/aws/VAWS-004.md#attempt-3--pass) passed criterion 7. Attempt 2 covers the rest, including the control. |
| VAWS-005 | use-case | Your own logic beside the helpers | PASS | Custom worker joined in 91 s, passed disk readback and EC2 attachment, and left in 75 s. Other criteria and control passed in attempt 1. [Attempt 4](evidence/aws/VAWS-005.md) |
