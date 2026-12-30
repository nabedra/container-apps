# VROLL-002 on 1.2.12, second attempt, with the corrected check

**FAIL**, 2026-12-30, for sentence (8): **19 of 20 good versions took over.** 1.2.12 stopped one that was no worse than the version
before it. The sentence that failed on [the first attempt](../../../1.2.12/daemon/evidence/recheck/VROLL-002.md), (5), passes: the
numbers in the message are the numbers on the wire. Everything else passes.
[Record](../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv) · [What changed in the check](../helpers/VROLL-002/EXPECTED.md)

- **Program:** `nca 1.2.12`, SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, the same file as in the
  first attempt.
- **Check:** frozen as `4d760985d` before the run.
- **Machine:** one laptop with 16 CPUs, 23 GB and Docker 29.1.3 in WSL (kernel 6.18). Three containers with systemd are the
  machines, two of them serve HTTP. 01:39 to 02:12 UTC, load 1.7 at the start and at most 3.1. No compiler ran and no other build
  overlapped. Eight containers of other work stayed up ([environment](assets/VROLL-002/environment.txt)).

The judge says 48 PASS, 0 FAIL, 1 NOT OBSERVED ([output](assets/VROLL-002/result.txt)). **The one is (8), and it counts as FAIL
here.** The judge compares the answers of each version with those of the one before. A version that was stopped has none, so it
said "not observed" about a deploy that it had seen fail. That is corrected after this run, in a commit of its own.

## Corrected on 2026-12-30

The verdict and the output of the run stay as they were.

| | It said | It is | Why |
| --- | --- | --- | --- |
| Second tries in (8) | "Without second tries": fl4 had 78 of 963 on machine 1, and the chance was 8.4 in a million | 83 of 1,022, also 8.1%, and 9.2 in a million | The program does count the second try as an answer of the version before. It leaves it out only in a rollout with steps, and `flaky` has none. [Its own code](assets/VROLL-002-1.3.0/replay.txt) names 83 of 1,022 at the stop |
| Other work beside the run | "No other build overlapped" | True, but small Docker runs of another session went on until about 01:42 UTC, in the first three minutes | That session said so afterwards. The log shows two more containers at 01:40:23 to 01:40:44. Only (a) was judged by 01:42, and (8) began at 01:58:26 |

The limit is 10 in a million, so fl5 is stopped with either number. The table of (8) below still shows the answers without second
tries.

## (5): how many of how many requests broke

| | The message | On the wire at that moment | Reached a pod, in all | The check before | Now |
| --- | --- | --- | ---: | --- | --- |
| (a) 500 to all | 5 of 5 | 6 of 6, the last one 0.19 s old | 6 | PASS | PASS |
| (b) 500 to 30% | 7 of 21 | 7 of 24, the last good ones within 0.34 s | 24 | PASS | PASS |
| (c) closes the connection | 5 of 5 | 6 of 6, the last one 0.20 s old | 6 | PASS | PASS |
| **(d) exits after 3 s** | **6 of 149** | **6 of 149** | 144 | **FAIL** | **PASS** |
| (e) never answers | 6 of 6 | 8 of 8, two in the last 0.04 s | 42 | PASS | PASS |
| (f) 500 after 5 s | 11 of 393 | 18 of 400 | 400 | PASS | PASS |

In (d) six requests got RST as the answer to their SYN. The pods never saw them. Only one pair of numbers passes there, and it is
the one that the program named. [Each request](assets/VROLL-002/wire.jsonl.gz), [messages and times](assets/VROLL-002/said.json).

**It still catches wrong numbers.** The same run was judged again with other numbers in the deploy, the status and the event. All
37 were FAIL, among them for (d) 7 of 149, 6 of 150, 9 of 149, 6 of 161 and 6 of 143 ([output](assets/VROLL-002/others.txt)).

## (8): a good version was stopped

`flaky` answers 500 to a tenth of its requests, in all 21 versions alike. The fifth deploy ended with "the new version failed 115
of 976 requests (500), the version before keeps serving". The version before kept serving, as it should after a failed trial.

| Answers, without second tries | Machine 1 | Machine 2 |
| --- | --- | --- |
| fl5, the new one | 68 of 486, 14.0% | 47 of 495, 9.5% |
| fl4, the one before | 78 of 963, **8.1%** | 101 of 964, 10.5% |
| All versions of the minute before | 361 of 3,708, 9.7% | 395 of 3,707, 10.7% |
| Least chance, compared with fl4 | **8.4 in a million: stopped** | 6 in a hundred |
| Least chance, compared with that minute | 450 in a million | 7 in a hundred |

- **Why.** When a version takes over, 1.2.12 begins the comparison with that version's own answers (`keep()` in
  `daemon/src/ingress/trial.rs`). fl5 came 16 s after fl4. So the old share came from 963 answers, 8.1% by chance, and the rule
  takes it as exact. The limit is 10 in a million. The program's log names the same moment: `asked=486 broken=68` on machine 1.
- **How often.** Good trials calculated with 1,000 old answers were stopped 36 times in 20,000 at one machine. That is about 7% of
  runs with 20 deploys. The lead's own rough estimate is 0.1% of deploys. The rule means to stop 0.001%.
- **It is not new.** The first attempt on 1.2.12 and the final run on 1.2.6 had 20 of 20. The comparison is in the source since
  `64c8fec7a` of 2026-12-24, and the same in `release/1.3.0` on the day of this run.
- **To replay it:** [all answers of fl1 to fl5 on both machines, in order](assets/VROLL-002/eight.jsonl.gz),
  [the calculation](assets/VROLL-002/eight.py), [its output](assets/VROLL-002/eight.txt).

## The rest

| | GET failed | POST failed (limit) | From the old version, for 60 s | The next good version |
| --- | ---: | ---: | ---: | ---: |
| (a) | 0 of 8,785 | 2 of 1,756 (10) | 7,200 of 7,200 | 12.9 s |
| (b) | 0 of 9,051 | 1 of 1,810 (10) | 7,200 of 7,200 | 13.0 s |
| (c) | 0 of 8,775 | 1 of 1,754 (10) | 7,201 of 7,201 | 13.0 s |
| (d) | 0 of 8,929 | 0 of 1,786 (10) | 7,200 of 7,200 | 12.5 s |
| (e) | 0 of 9,026 | 6 of 1,806 (15) | 7,200 of 7,200 | 12.4 s |
| (f) | 0 of 9,276 | 3 of 1,855 (10) | 7,200 of 7,200 | 13.0 s |

No old container stopped or restarted, and each bad version stayed declared.

| | Wanted | Seen |
| --- | --- | --- |
| 9. The leader killed 0.10 s after (a) is ready | (a) gets nothing 3 s after its first 500 | last request after 0.32 and 0.34 s |
| 9. One ingress cut off from the controller, 0.09 s after | the same | last request after 0.34 and 0.50 s |
| 10. A third version during the trial of (a) | old, then third | 2,788 of 2,788, nothing left of (a) |

## The control and k3s, both missing on the first attempt

- **The control fails, as it has to.** [control.patch](../helpers/VROLL-002/control.patch) on `v1.2.12`, SHA-256
  `d3918421fcb745175a065311534e317794424ffdfd648d85d397d3aefe2ddd9a`. With version (a), 6,662 of 8,849 GET and 1,352 of 1,770 POST
  failed, 843 of 7,200 requests got the old version, and the deploy became ready: (1), (2) and (3) FAIL
  ([output](assets/VROLL-002/control.txt)).
- **k3s beside it, without a limit:** with the same version (a), 6,729 of 7,199 requests failed in 60 s, 5,618 of them GET
  ([numbers](assets/VROLL-002/k3s.json)). v1.33.6+k3s1, image digest
  `sha256:d7119ab9e0054692a86a8eda454f2d3370dafc1c3a96b3ace5c5599f0c1e9f15`.

## Tries before the run

None of these counts. They set the two times in EXPECTED.md and found a fault in the new check.

- 16 single cases, and all steps once with short counts. (5) passed in all 22 cases, at loads of 1 to 12.
- The load numbers its requests from 0 again after (8). In the try with short counts the check then matched answers of nine
  minutes later and allowed too much. Corrected before the freeze.
- That try ran beside six builds of other work without the lock (01:02 to 01:17 UTC), at a load of 10. The disk stood still for about 17 s, so (1) to (3) of (d) were not
  observed, and the step with the cut ended early. On the quiet laptop neither happened.

## Not observed

- Real machines and a real network: the three machines share one kernel, one disk and one clock.
- (5) in the deploys of (9) and (10). The record asks for it in (a) to (f).

**Attempts:** 2 of 2 on 1.2.12.

## Again

```bash
docs/testing/1.2.12-rollouts/daemon/helpers/VROLL-002/run.sh NCA "$(mktemp -d)/run" product
```

`NCA` is the program. It needs Docker, a quiet computer and 35 minutes.
