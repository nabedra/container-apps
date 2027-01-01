# daemon 1.3.2, a controller that is lost during an update

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VUPD-008 | An update goes on when a controller is lost for good | liveness | FAIL | [Evidence](evidence/lost_controllers/VUPD-008.md). Third round: 12 of 13 cases. After the loss of the leader one deploy of 70 was not ready in time |
| VUPD-009 | A cluster on 1.3.1 or 1.2.12 moves itself to 1.3.2 and loses no request, deploy or data | use-case | PASS | [Evidence](evidence/self_update/VUPD-009.md) |
