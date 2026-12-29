# VSTEP-001 · PASS

One official run on 2026-12-29, 11:48 to 11:54 UTC, with the release build of `ffa9b08fa` of `release/1.2.12`, SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The [check](../../helpers/VSTEP-001/check.py) and
its harness as in `cad931126`. Three Docker machines on the laptop, m1 and m2 ingress, under both locks for timed
checks: load at most 1.7, no compiler and no other cluster in 42 samples
([environment.txt](assets/VSTEP-001/environment.txt), [laptop.tsv](assets/VSTEP-001/laptop.tsv)).

2,000 visitors with a cookie jar made 200.0 requests a second, 28,323 at m1 and 28,354 at m2, 99% of them sent at most
1.3 ms late. Which version a visitor got comes from the answers, when a pod was ready and gone from the pods' own logs
and from Docker, and only (6) from the API.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Visitors with the new version at 5% | 3-7% | **4.45%** (89 of 2,000) |
| 1 | at 20% | 17-23% | **18.75%** (375 of 2,000) |
| 1 | at 50% | 46-54% | **49.25%** (985 of 2,000) |
| 2 | How long each share lasted, without a command | 60-75 s | **60.09, 60.11, 60.06 s** |
| 3 | New pods ready in the three steps | 1, 2, 4 | **1, 2, 4**, reached 0.00, 0.65 and 0.71 s into the step and held to its end, never more |
| 3 | Old pods ready in the three steps | 4 | **4** at every moment |
| 4 | The last answer of the version before, after the last step | within 5 s | **none after it**: the last one ended before the first visitor moved |
| 4 | The 4 old pods stay ready after the rollout passed | 60 s | **60.1-60.4 s** until the first was told to stop |
| 4 | and are gone | 45 s later at most | **61.2-61.5 s** after it passed, so about 1 s later |
| 5 | Failed requests | 0 | **0 of 56,677**, all recorded, all with status 200 |
| 6 | The deployment | ready | **ready** |
| 6 | Share and next share in the status | right in each step | **5 then 20, 20 then 50, 50 then 100** in all of 231, 232 and 231 answers |
| 6 | The time of the next change against the change | 3 s | **0.18, 0.14, 0.08 s** early |
| 6 | Ready pods of both versions at the end of each step | as the pods say | **1 and 4, 2 and 4, 4 and 4** |
| 6 | Requests of the new version at the end of each step | shown | **525, 2,752, 8,599**, the visitors had 534, 2,787, 8,677 |
| 6 | Requests of the version before | shown | **11,495, 21,230, 27,396**. The visitors had 11,456, 21,235, 27,322 since the first new answer, and 159 more since the deploy |
| 6 | Events of the 3 changes | one each | **5 to 20, 20 to 50, 50 to 100**, each once, `by` `time`, and no other |
| 7 | The app without the declaration: last answer of its old version after its last new pod was ready | under 4 s | **2.0 s**. From 4 s on 2,314 of 2,314 answers were new. 0 of 3,096 failed |

The other app was deployed during the 20% step, with 100 requests a second of its own.

Raw: [result.json](assets/VSTEP-001/run/result.json), [each second](assets/VSTEP-001/run/by-second.tsv),
[each visitor](assets/VSTEP-001/run/visitors.tsv.gz) with its answers of both versions in each step,
[every request within 1 s of a change](assets/VSTEP-001/run/around-the-changes.tsv.gz),
[pods](assets/VSTEP-001/run/pods.json), [events](assets/VSTEP-001/run/events.json),
[the status four times a second](assets/VSTEP-001/run/status.jsonl.gz) with the token of the preview link taken out, and
[the other app](assets/VSTEP-001/run/other-by-second.tsv). A count over the raw load without the check gave the same
three shares and no failure.

## Negative control

The release build of 1.2.11 (SHA-256 `ec294cb5c63893152e46e16b4df12dd4263a0c1080b3d10fac1f2f6fb8d02506`), right after
the run, with the same app without the declaration, the same visitors and the same measurement (`--control`). In the
60 s after the first new answer **100%** of the visitors had the new version, and (1) wants 3-7%. The last old answer came
after 2.0 s ([result.json](assets/VSTEP-001/control/result.json), [each second](assets/VSTEP-001/control/by-second.tsv)).

## How it was read

The lead agreed to these three readings before the run.

| | The record says | The plan or the product says | Reading | Taken literally |
| --- | --- | --- | --- | --- |
| 2 | "Each share changes 60-75 s after it came into effect" | The clock starts at "the later of the commit that set it and the moment the pods that this share needs were all ready" | Both ends are what the visitors saw. They see a change late, by chance up to 0.5 s at 5%, so a step of exactly 60 s could measure 59.9 s. Each end therefore also has the earliest moment at which it can have been, at most 1 s before: the event of the change, or the last status without the share. A step is too short only if it is so from the earliest on | **Holds too**: 60.09, 60.11, 60.06 s. The reading decided nothing. From the earliest on it is 60.62, 60.14, 60.08 s |
| 3 | "1, 2 and 4 new pods are ready in the three steps" | "A step runs as many new pods as the *next* share needs", and they start when the step does | The number is reached within the step, held to its end and never exceeded | At the first instant of the steps 1, 1 and 2 were ready |
| 4 | "ready for 60 s after the rollout passed and gone 45 s later" | No event says that it passed. "The 1.2.6 trial of 10 seconds judges it once more", then the deployment is ready | It passed when the deployment became ready, asked every 0.25 s and so known within 0.3 s. Here 10.9-11.2 s after the last step | The limits hold at both ends of these 0.3 s |

- (6) does not say how close the request counts have to be. The check wants them within 10% of what the visitors had. They
  were at most 1.7% behind, because an ingress machine reports from time to time.

## Before the run

- The check was tried with short steps on `ee663e560`, an earlier build. After that the reading of (2) went into it.
  It ran once live on the final build, with steps of 15 s and under the same lock, right before the run: all seven held.
  Nothing in the check changed after that.
- In the tries 6.0% and 22.5% of the visitors had the new version at 5% and 20%. That was chance: asked with each of the
  10,000 cookie numbers, `ee663e560` gave exactly 500, 2,000 and 5,000 of them the new version. A right product misses one
  of the three bands about once in 800 runs.

## Not observed

- Only `GET` over HTTP/1.1 without TLS, and only visitors who keep cookies. VSTEP-002 has the others.
- The pods stop within a second or two. With a program that uses its whole `stop_timeout` (30 s by default) they would
  be gone later, still inside the 45 s.
- Nothing went wrong during this rollout. VSTEP-004 and VSTEP-008 are about that.

## Again

```bash
cd docs/testing/1.2.12/daemon/helpers/VSTEP-001
python3 check.py NCA "$(mktemp -d)/run"                  # 5 minutes
python3 check.py NCA_1.2.11 "$(mktemp -d)/run" --control   # 2 minutes
```
