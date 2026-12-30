# daemon 1.2.12, rollouts

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VROLL-003 | A rolling update loses no request | use-case | PASS | [0 of 20,392 requests failed in three updates. New pods got their first request 28 to 351 ms after the ready check, old pods their last 8.48 s or more before SIGTERM. The control failed 290 of 6,369 in the one update in which it killed all three old containers](evidence/rollouts/VROLL-003.md). Replaces COR-082 |
| VROLL-004 | A new version answers as soon as it is ready | use-case | PASS | [First answer 0.038 s after the ready check at the latest, 0.019 s in a one-pod app with a local volume, and 0 of 20,800 requests failed. The control with a wait of 10 s answered after 10.02 to 10.04 s in both](evidence/rollouts/VROLL-004.md). Replaces VROLL-001 |
