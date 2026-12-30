# A run or a pod that waits for a label, on a live cluster

A check of PR #1053 (`2e760ae1d`, `daemon/src/state/dispatch.rs`) on `release/1.3.0`, on 2026-12-30, 02:49 to 03:03 UTC. No record
and no change of an old verdict.

**PASS at the first attempt. With the fix a waiting run or pod is assigned as soon as the label request is answered. Without it
the wait is about half a second and up to a whole one.**

| From the answer of the label request, 20 tries each | With the fix | Without it |
| --- | --- | --- |
| **Run assigned** | median **1 ms**, worst **2 ms** | median **492 ms**, worst 978 ms, best 12 ms |
| **Pod assigned** | median **1 ms**, worst **3 ms** | median **489 ms**, worst 947 ms, best 18 ms |
| Run's container started | median 421 ms, 254 to 817 ms | median 813 ms, 392 to 1,336 ms |
| Pod's container started | median 176 ms, 152 to 703 ms | median 660 ms, 192 to 1,104 ms |
| Label sent to the leader, assigned (10 runs, 10 pods) | median 2 and 2 ms | median 545 and 526 ms |
| Label sent to another machine, assigned (10 runs, 10 pods) | median 1 and 0 ms | median 416 and 448 ms |

Some assignments came up to 4 ms before the answer: both follow from the same commit. By the leader's two stamps alone, from the
label's log entry to the one of the assignment, the medians are 11 ms (runs) and 13 ms (pods) with the fix, 502 and 499 ms without.

| | With the fix | Without it |
| --- | --- | --- |
| (3) 3 runs and 3 pods: the same request 6 times more, and the label written 3 times more with other keys | 36 of 36 got the first answer, 18 of 18 the label. One assignment and one start each, no error. Each run succeeded at its first attempt | The same |
| (4) A run and a pod whose label nobody has | Waited 93 s while other labels were written. Then a machine got it: assigned 1 and 0 ms after the answer | Waited 97 s. Assigned after 228 and 225 ms |
| (4) The label is taken away while its pod runs there | The pod stayed, the same container, for 12 s and through the rest. A second pod and a run waited, and were assigned at once when the label was back | The same, assigned after 32 and 35 ms |

`docs/api/v3.md` does not say what becomes of a pod whose machine loses the label. This is what the program does, before and after
the fix.

## Seen on the way

- **The label now also closes the shortage at once.** In four tries with the fix a `shortage` entry stands between the label and the
  assignment. [A later run](assets/LABEL-WAKE/look.txt) of 8 runs and 8 pods for each build, which does not count, kept the whole log: it is
  the `close` of the episode that the waiting pod had opened, and sends no event. Both builds wrote as many `shortage` entries (25
  `open`, 25 `close`, 1 `emit`) and the same number of events of each type.
- **Four label requests with the fix took 65 to 512 ms to be answered**, all in the first eight tries, at a load above 7. The
  others took 8 to 36 ms. The assignment did not come later after those answers. Five machines of another check were up beside it.
- The SDK's text of `machines.label` says that labels "never affect scheduling". `requires` does read them.

## Not checked

- When the assignment was committed. The stamp is written when the leader proposes it, and the commit follows some milliseconds
  later, in both builds. The container's start is the upper limit.
- Runs of a schedule or of an event, app handlers, sandboxes, and an app with several pods at once.
- A change of the leader between the label and the assignment, a load above 8, and machines with a real network between them.
- That a repeated request wakes nobody. Seen is only that nothing comes of it.
- The program with the settings of a release (fat LTO). `release/1.3.0` has moved on since `001870b67`, in the sandboxes; `dispatch.rs`,
  `leader.rs`, `jobs` and `scheduler` are the same.

**Raw:** [with](assets/LABEL-WAKE/with/tries.tsv) and [without](assets/LABEL-WAKE/without/tries.tsv) every try, the
[numbers](assets/LABEL-WAKE/result.txt), [the run](assets/LABEL-WAKE/environment.txt), and in the same two folders `result.json` with (3)
and (4) and `log.tsv` with the entries of the leader's log.

```bash
cd docs/testing/1.2.12/daemon/helpers/recheck
python3 label_wake.py WITH WITHOUT "$(mktemp -d)/run"     # took 13 minutes, needs Docker
```

The rest was set before the run, in `2ca07614b`, and is unchanged.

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
