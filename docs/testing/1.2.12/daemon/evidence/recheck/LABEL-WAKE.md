# A run or a pod that waits for a label, on a live cluster

A check of PR #1053 (`2e760ae1d`, `daemon/src/state/dispatch.rs`) on `release/1.3.0`. No record and no change of an old verdict.
**Not run yet.** What follows was set before the counted run.

## What is asked

A run or a pod that `requires` a label which no machine has is assigned as soon as a machine gets the label, not only at the
leader's next pass, one a second. The [check](../../helpers/recheck/label_wake.py) says how each time is taken.

| | Limit | Why |
| --- | --- | --- |
| With the fix, from the answer of the label request to the assignment, 20 runs and 20 pods | Median at most 100 ms, each at most 300 ms, for each kind | A woken task waits at most 50 ms after its last pass (`COMMITTED_WAKE_SPACING`), and then has one pass to do |
| Without it, on the same commit with only `2e760ae1d` reverted | Median at least 300 ms, for each kind | The passes come once a second, so the wait is spread over 0 to 1 s. The requests are spread evenly over the second, so the median is about 500 ms minus the time that the answer takes |
| (3) The label request again with the same `Idempotency-Key`, and the label written again with another key, on all three machines, at once and after the start; 3 runs and 3 pods | Each repeat gets the first answer. One assignment, one container start, no error, no end but the run's own | |
| (4) A run and a pod whose label nobody has | Not assigned while the others get theirs, and assigned once when a machine gets it | |
| (4) A label that is taken away while its pod runs there | The pod stays, the same container, for 12 s and more. A second pod and a run that need the label wait, and start when it is back | `docs/api/v3.md` does not say what becomes of such a pod. In the code only new placements read the labels |

With the fix all of it has to hold. Without the fix only its limit decides: if it is not met, the check cannot see the fault and
says nothing about the fix. The limits are the ones proposed with the task; nothing in the code or in the short try spoke against
them.

## The programs

Two release builds of `001870b67` with thin LTO and 16 codegen units, from one folder.

| | SHA-256 |
| --- | --- |
| With the fix | `75d61f09d56b452be677c61611444aa3c7d07ce4c6d177a9f3b9a6101f71f96d` |
| Without it: `git revert --no-commit 2e760ae1d`, which changes `dispatch.rs` alone | `3cd50bfcf85dc90e19746b8c78cc4cf4f1e14d16f489807ac1d8fee6980f5654` |

## Tried before

Two short tries with 3 runs and 3 pods for each build. The first ended with an error of the check, on a laptop so busy that the
leader changed. The second went through: with the fix the assignment came at most 2 ms after the answer, without it 74 to 861 ms
after it.
