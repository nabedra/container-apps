# daemon 1.2.12, rollouts

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VROLL-003 | A rolling update loses no request | use-case | PENDING | Replaces COR-082. No check has run |
| VROLL-004 | A new version answers as soon as it is ready | use-case | PASS | [First answer 0.038 s after the ready check at the latest, 0.019 s in a one-pod app with a local volume, and 0 of 20,800 requests failed. The control with a wait of 10 s answered after 10.02 to 10.04 s in both](evidence/rollouts/VROLL-004.md). Replaces VROLL-001 |
