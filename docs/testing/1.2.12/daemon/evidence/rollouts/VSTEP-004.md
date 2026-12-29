# VSTEP-004 · PASS

First attempt, one run of 18 minutes on 2026-12-29, 12:56 to 13:14 UTC, on `nca` 1.2.12 built from
`ffa9b08fafbd8503a9463bea1ec1395dcbc9b2fd` of `release/1.2.12`, SHA-256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, with the
[check](../../helpers/VSTEP-004/check.py) of `b3d9fce20`. The verdict rests on the readings [below](#how-it-was-read),
agreed before the run. Read by the letter, (7) does not hold in the last 10 seconds of a rollout.

Three Docker machines on one laptop, m1 and m2 ingress. Each app has 4 pods, a route and steps 5 and 50 of 90 s, and
gets 100 `GET` and 20 `POST` a second in turn over both ingress machines, from clients that keep no cookie. Load at most
2.9, no compiler and no other cluster in 116 samples ([environment.txt](assets/VSTEP-004/environment.txt),
[laptop.tsv](assets/VSTEP-004/laptop.tsv)). 99% of the requests were sent at most 1.3 ms late.

What the new version got is what its pods logged. What failed is what the clients saw: every request was recorded, and
none was sent twice by a client.

## (1) to (3): five versions that break

| | (a) 500 | (b) 500 to 30% | (c) closes | (d) never answers | (e) 500 after 40 s |
| --- | --- | --- | --- | --- | --- |
| (1) Last request of the new version, after the first broken one | **1.20 s** | **5.94 s** | **1.90 s** | **4.42 s** | **2.74 s** |
| Limit | 15 s | 90 s | 15 s | 20 s | 15 s |
| Requests it got, broken | 10, 10 | 34, 13 | 11, 11 | 27, 27 | 253, 14 |
| (2) Failed `GET`, limit | **0**, 0 | **0**, 0 | **0**, 0 | **0**, 15 with `POST` | **0**, 0 |
| (2) Failed `POST`, limit | **2**, 12 | **1**, 12 | **1**, 12 | **6**, 15 with `GET` | **1**, 12 |
| Broke and yet got a 200 from the version before | 8 | 12 | 10 | 21 | 13 |
| (3) Old containers stopped or restarted, of 4 | **0** | **0** | **0** | **0** | **0** |
| (3) Deploy | failed | failed | failed | failed | failed |
| (3) What the status and one event say broke | 9 of 9 (500) | 13 of 33 (500) | 10 of 10 (connection closed without an answer) | 7 of 7 (no answer within 3 s) | 14 of 253 (500) |

- After its last one no broken version got a request until the next version was deployed, at least 35 s past the limit.
  The clients then had answers of the version before only, over both ingress machines.
- Of all 46,826 requests of this part 11 failed, all of them `POST`: four with 500, three with 502, four without an
  answer in 30 s.
- The status and the event have the same sentence, as "the new version failed 9 of 9 requests (500), the version before
  keeps serving". The event is `app.degraded`. Beside it is one `app.rollout` with `by` `failure`, without a reason.

## (4) to (7)

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 4 | Requests to an address that answers after 5 s, in a good version | 20 of 20 get their 200 | **20 of 20** from the new version after 5.0 s, 11 at 5% and 9 at 50%. The version before was asked 0 times. The rollout went to its end |
| 5 | A version with 10% of 500 like the one before | 3 of 3 pass | **3 of 3**. Broken: 9.9, 9.4 and 10.2% of the new one, 10.0, 10.2 and 10.2% of the one before |
| 6 | Both answer 500 to everything for 20 s | goes on to its end | **went to its end**, with such 20 s from second 35 of *each* step. All 2,376 requests failed in both; the pods began within 0.05 s of each other |
| 7 | One exit of one container, 3.2 s after it got ready | fails | **failed** 0.5 s later: "the new version exited with code 1" |
| 7 | Exits 16, 31 and 47 s after the share was in effect | the third fails | **not after the first, not after the second, failed 0.5 s after the third**: "exited 3 times, last with code 1" |
| 7 | The same with 2 of the 4 old containers at each of the three | the third does not | **went to its end**: 3 exits of 2 new pods, 6 of 4 old ones |

[result.json](assets/VSTEP-004/run/result.json) has every number, [requests-at-the-new-versions.tsv](assets/VSTEP-004/run/requests-at-the-new-versions.tsv)
each request that a broken version got, and [run/](assets/VSTEP-004/run) also the failed requests, each second, the
events, what Docker did, and each change of the status.

## Negative control

The same files (tree `57c6b7ef4`) with [never-fails.diff](../../helpers/VSTEP-004/never-fails.diff): what breaks never
fails a step. SHA-256 `5042b477a5fb611a18fb3d6f1a036ee34fbe6f34bed284fcdb652406a51338fa`. With the same check it
**fails (1) for (a)**: the new version still got requests **49.9 s** after the first broken one (limit 15 s), 275 by
then, when the check stopped looking. The rollout was in progress and 18 `POST` had failed
([result.json](assets/VSTEP-004/control/result.json)).

## How it was read

| | The record says | The plan or the product says | Reading | Taken literally |
| --- | --- | --- | --- | --- |
| 7 | "In a rollout older than that the first two exits do not and the third does" | "**At 100 %** nobody is left to compare with. The 1.2.6 rule applies for its 10 seconds": there one exit is enough | It speaks of the steps | **Does not hold in the last 10 s.** This run has no exit there. In a try with `ee663e560` and a step of 30 s the second exit fell into them and failed the rollout |
| 7 | "When the pods of the version before exit as often" | "only if the new pods exited more than twice as often per pod as the ones before" | As often for each pod: 1.5 exits per pod at both | With as many exits in all, 3 and 3, it would be exactly twice as often per pod, which is not more. Not run |
| 4 | "20 of 20 requests", not when | "An answer that has not begun after 3 seconds counts as broken" and is not cut off in a step | Spread over both steps, one each 8.4 s | All at once [stops the version](#not-judged-20-slow-requests-at-once), and each still gets a 200 |
| 2 | "fails", not after how long | | No whole answer below 500 in 30 s | The four without an answer would also have failed after 10 s |
| 3 | "how many of how many requests broke" | "Each ingress machine judges alone" | The count of the machine that noticed is enough | The sentence has more than that: see below |

- (1) counts from the arrival of the first broken request. In (d) the 3 s until it counts are inside the 4.42 s.
- **The numbers in (3) are those the leader had when the rollout failed**: of the machine that noticed, and what the other
  one had reported by then. In (a) m2 noticed with 7 of 7 and the sentence says 9 of 9. In (d) m1 noticed with 5 of 5, the
  sentence says 7 of 7, and 27 broke in the end ([what both logged](assets/VSTEP-004/ingress.txt)).

## Not judged: 20 slow requests at once

Asked for by the lead, after everything else and without a part in the verdict. A good version, 15 s into the step of 5%,
got 20 `GET` that take 5 s within 0.01 s, 10 over each ingress machine.

- **It stopped.** The deploy failed **3.2 s** after they were sent, with "the new version failed 10 of 119 requests (no
  answer within 3 s), the version before keeps serving". Both ingress machines noticed it by themselves, each with 10 slow
  ones among 65 and 66 requests.
- All 20 got a 200, from the version before, which was asked again: after 8.2 s instead of 5.
- `ee663e560` did the same in a try: 3.2 s, "20 of 132", 20 answers after 8.2 s.
- By the rule in the plan about 9 slow answers within 10 s at one ingress machine are enough at this load, when the
  version before has none. That is computed, not measured. It takes more at a larger share or with more requests, and
  none stop it when the version before is as slow.

## Seen besides

- In (d) four `POST` got no answer in 30 s. They were at the one new pod that stays after a failure, so that its logs
  can be read, and there such a client waits until it gives up. Two others got a 502 when the other new pod stopped,
  1.3 s after the rollout had failed.
- No number differs clearly from the tries with `ee663e560`: there the last request came after 1.3 to 5.4 s, and at most 4
  requests failed in a case.

## Not observed

- HTTP/2, TLS and clients with cookies. VSTEP-002 has those, with a good version.
- A version that begins to break at 50%: all five did at 5%. More requests break there until it is stopped.
- A version that breaks only a little more than the one before. VSTEP-005 gives the rule such ones.
- (5) shows that three good versions passed. How rarely one is stopped is VSTEP-005.

## Before the run

- Tries with short steps on `ee663e560`, none of them an attempt. They corrected the check: from which event it reads, and
  that all pods are told to break at one moment. (7) needs steps of at least 60 s.
- After them only the part that is not judged was added, before the run. It ran once on `ee663e560` right before,
  under the same lock, to see that a cluster forms. Nothing changed after that.

## Again

```bash
cd docs/testing/1.2.12/daemon/helpers/VSTEP-004
python3 check.py NCA "$(mktemp -d)/run"                        # 18 minutes
python3 check.py NEVER_FAILS "$(mktemp -d)/run" --control      # 2 minutes
```
