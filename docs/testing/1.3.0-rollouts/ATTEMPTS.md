# Attempts

Two for each record. A fix round that touches a sentence of a record uses one of them.

| Record | Used | What happened |
| --- | --- | --- |
| VROLL-005 | 1 | FAIL on 1.3.0, as expected. The check was frozen in `613b46030`. Before it four short tries of the program and one of the control, not counted. The control of the judge missed 1 of 347 wrong numbers, because the last deploy of (j) had too few POST for it. The check was not changed |
| VROLL-005 | 2 | PASS on 1.3.1, `868b8f34d`, with the same frozen check. The control of the judge missed 2 of 286 wrong numbers in one of the two halves. The check was not changed |
| VROLL-002 | 1 | PASS on 1.3.1, `868b8f34d`. The control of the judge missed 1 of 37 wrong numbers. The check was not changed. Before it the old and the new patch of the control on candidates of 1.3.1, not counted |
