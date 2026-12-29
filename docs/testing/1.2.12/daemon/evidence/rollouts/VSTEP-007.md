# VSTEP-007 · PASS

First attempt, one run on 2026-12-29, 13:17 to 13:36 UTC, with the release build of `ffa9b08fa` of `release/1.2.12`,
SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The
[check](../../helpers/VSTEP-007/check.py) and its harness as in `12ef251c7`. The verdict on (4) and the negative control
rest on two readings [below](#how-it-was-read), which the lead gave before the run.

Four Docker machines on the laptop, m1 and m2 ingress, m1 to m3 controllers, m4 a worker, once for (1), (2), (3), (5)
and (6), and four new ones for (4). Each part has an app and visitors of its own. The run held the lock of the laptop:
load at most 1.9, no compiler and no other cluster in 106 samples ([environment.txt](assets/VSTEP-007/environment.txt),
[laptop.tsv](assets/VSTEP-007/laptop.tsv)).

Version 1 is image 1 and blue, version 2 image 2 and green, steps 5 and 50 without a time. 1,000 visitors with cookies
made 100.0 requests a second. When a pod was ready is from its own log and its end from Docker, what it answered is what
visitors got, and the status was read four times a second beside it.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | 4 pods of version 1 ready again after m4 was killed at 5%. m1 led, and m4 had one of them | 120 s | **66.5 s**. The cluster gave the pod up after 64.8 s |
| 1 | What each of the 4 answered after that | image 1, blue | **485 to 489 times image 1 blue**, nothing else |
| 2 | Ready pods of version 1 while m4 was drained at 5% | never under 4 | **4 at least**, by the pods' logs and in 174 answers of the API. The new one was ready after 0.7 s, the old one was told to stop 10.1 s later |
| 2 | What the pod that moved answered | image 1, blue | **766 times image 1 blue**, nothing else |
| 3 | Scaled to 8 at 5%: 8 pods of version 1, 4 of version 2 | 60 s | **1.9 s and 1.8 s**. Each of the 8 answered only image 1 blue |
| 3 | Scaled to 4 again | 4 and 2 remain | **4 and 2**, after 0.1 s. They are pods from before, and none was started again |
| 4 | (1) after version 2 failed by itself, 10 of 10 requests with 500 | 120 s | **64.9 s**, and each of the 4 answered only image 1 blue |
| 4 | Scaled to 8 after it: pods of version 1 | 8 in 60 s | **8 after 0.85 s**, each with only image 1 blue. Of version 2 there was **1**, before and after |
| 5 | Pods wanted by the app that scales with requests, 34 to 36 at once and 10 for each pod | the same | **4** in all of 1,585 answers: 92 s before, 90 s at 5%, 90 s at 50%, 33 s at 100% and 90 s after |
| 5 | Pods wanted by the app that scales with memory, each pod at 87% of the target | the same | **4** in all of 1,585 answers, over the same times |
| 6 | The app that may sleep, at 5% without a request, with a cooldown of 30 s | awake | **awake for all of 181 s**: 1 pod wanted in 725 answers, both pods ready and never started again. The same app without a rollout slept after 29 s |
| 7 | Failed requests, apart from those in flight at the killed machine | 0 | **0 of 82,422**, all recorded, all with status 200. In flight at the kills: none failed either. 7,599 of them are from the extra part of the control below |

The share stayed at 5% all through (1), (2) and (3). 6,068 of the requests were `POST`.
[A count over the raw loads](assets/VSTEP-007/raw-count.tsv) without the check gave the same.

Raw: [result.json](assets/VSTEP-007/run/result.json) with every number of the check, and for each part its events and
ready pods (`.json`), each change of the status (`-status.tsv`) and the visitors (`-visitors.tsv`) in
[run](assets/VSTEP-007/run).

## Negative control

The release build of 1.2.11 (SHA-256 `ec294cb5c63893152e46e16b4df12dd4263a0c1080b3d10fac1f2f6fb8d02506`), right after the
run, with the same check. Its apps cannot declare steps, so version 2 failed in the trial of 10 seconds.

- **A drained machine** ([control-drained](assets/VSTEP-007/control-drained)): the pod of version 1 came back as
  **image 1 with green**, as the record says. It had the variables of version 2 and so broke all of the 792 requests that
  it got. In the run on 1.2.12 the same part gave image 1 blue 790 times, and 0 of 7,599 requests failed.
- **A killed machine** ([control-killed](assets/VSTEP-007/control-killed)): the pod **never came back**, not in the 348 s
  that were watched, 176 of them with the machine back. Scaled to 8, 3 pods of version 1 were ready and stayed 3. So (4)
  fails there too, but no pod came back green.

## How it was read

| | The record says | The plan or the product says | Reading | Taken literally |
| --- | --- | --- | --- | --- |
| 4 | "(1) and the first half of (3) hold as well", and (3) begins "8 pods of version 1 are ready within 60 s, and 4 of version 2" | A version that failed gets "nothing any more" ([plan](../../../../../../plans/1.2.12/gradual-rollouts.md)), and "the new pod that failed stays too, so that its logs and its reason can be read" ([API](../../../../../api/v3.md)) | The first half is "8 pods of version 1 are ready within 60 s". A failed version is not scaled | With "and 4 of version 2" it **does not hold**: version 2 had 1 pod |
| Control | "a pod that is lost after a failed deploy comes back as image 1 with green" | The specification says "lost, drained or added by scaling" | The drained pod is the lost one | For a killed machine it **does not hold**: on 1.2.11 the pod never comes back |

Two more, which only make it harder: "in flight at the killed machine" is a request that had begun before the machine was
gone, and "no request fails" includes `POST` in (1), (2) and (3).

## Against the tries

The tries ran on `ee663e560`, before #972 changed how long a pod of the version before keeps its place. No number moved
beyond what the tries differ among themselves.

| | Tries | This run |
| --- | --- | --- |
| (1) 4 pods again | 63.9 to 69.2 s, four times | 66.5 s |
| (4) 4 pods again | 65.5 and 67.2 s | 64.9 s |
| (3) 8 pods | 1.5 to 3.9 s | 1.9 s |
| (2) The new pod ready after the drain | 1.1 to 1.4 s, on a busier laptop | 0.7 s |
| (2) The old one stays after that | 10 s | 10.1 s |

## Seen besides

- After a kill 25 requests in (1) and 15 in (4) took 1.0 s, all begun in the first 1.1 s after it: they were tried at the
  dead pod first. From then on no answer was slow.
- 18 s after m4 was back from the kill of (1), **m1 and m2 did not reach each other's pods** for about 4 s, though nobody
  had touched them ([their logs](assets/VSTEP-007/run/machines-that-did-not-answer.txt)). 27 requests of the next app took
  1.0 s and none failed. It happened once, and in none of the other five clusters whose logs were compared.

## Not observed

- **A lost pod whose slot also has a pod of version 2.** At 5% version 2 had the slots 0 and 1, on m1 and m2, which are
  ingress. The pod that was killed or drained was always that of slot 3, on m4. The API document has another rule for a
  slot with a new pod, and #972 changed it.
- A pod lost while the version before is kept, after everybody has the new one. The specification names it, the criteria
  do not.
- The command of version 1: only its image and a variable were compared, as the criteria say.
- Pods of the two versions that use different amounts of memory.
- `POST` in (4) to (6), HTTP/2 and TLS. A drained controller or ingress machine.
- Real machines. These share one kernel, one disk and one clock.

## Before the run

The tries were no attempts: short times and an earlier build. They found two faults of the check. It rounded times and so
missed the moment at which 4 and 2 pods were left. And its load for (5) was constant in total but not at each ingress
machine, which report at different moments, so that 3 to 5 pods were wanted even before the rollout. After the last whole
try only the wait for room to boot a killed machine was added, which the harness asks for. Right before the run, under the
same lock, a short try of (1) on `ee663e560` showed that the check works with the merged harness.

## Again

```bash
cd docs/testing/1.2.12/daemon/helpers/VSTEP-007
python3 check.py NCA "$(mktemp -d)/run"                                        # 18 minutes
python3 check.py NCA_1.2.11 "$(mktemp -d)/run" --control --only faileddrain    # 2 minutes
python3 check.py NCA_1.2.11 "$(mktemp -d)/run" --control --only failed         # 7 minutes
```
