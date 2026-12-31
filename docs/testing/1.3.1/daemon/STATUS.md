# daemon 1.3.1, the update from 1.2.12

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VUPD-006 | A cluster on 1.2.12 moves itself to 1.3.1 and loses no request, deploy or data | use-case | PASS | [All 53 sentences and the control observed](evidence/self_update/VUPD-006.md) on AWS on 2026-12-31 |
| VUPD-007 | An update from 1.2.12 to 1.3.1 that does not go straight through leaves the cluster whole | invariant | PASS | [All 32 sentences and the control observed](evidence/mixed_versions/VUPD-007.md) on 2026-12-31. Its note also says what happens when a controller is lost for good while an update is open |
