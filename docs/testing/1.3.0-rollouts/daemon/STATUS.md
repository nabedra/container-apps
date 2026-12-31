# daemon 1.3.0 and 1.3.1, rollouts

| ID | Name | Kind | Status | Note |
| --- | --- | --- | --- | --- |
| VROLL-005 | An update that fails leaves the last healthy version online | use-case | PASS | [1.3.1, `868b8f34d`: 0 of 34 bad versions took over, the old version of an app with a volume came back by itself in 6 of 6 failed updates, and all 63 good versions took over. The judge's own control missed 2 wrong numbers](evidence/rollouts/VROLL-005-1.3.1.md). [FAIL on 1.3.0: 25 of 25 bad versions took over after a slow or refused request at the old one, or with 2 requests a second or fewer. The old version of an app with a volume came back by itself in 0 of 6 failed updates. Versions that cannot start took over in 0 of 4, and all 23 good versions did take over](evidence/rollouts/VROLL-005.md) |
