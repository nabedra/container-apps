# daemon 1.3.2, a controller that is lost during an update

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VUPD-008 | An update goes on when a controller is lost for good | liveness | FAIL | [Evidence](evidence/lost_controllers/VUPD-008.md). 12 of 13 cases. When the leader restarts while a controller is being added, another one gets its turn too early |
| VUPD-009 | A cluster on 1.3.1 or 1.2.12 moves itself to 1.3.2 and loses no request, deploy or data | use-case | PASS | [Evidence](evidence/self_update/VUPD-009.md) |
