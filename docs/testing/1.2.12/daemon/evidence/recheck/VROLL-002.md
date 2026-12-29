# VROLL-002 on 1.2.12

**FAIL**, 2026-12-29, for one line of the check, and 1.2.11 fails the same line. **All six bad versions were stopped, no GET
failed, and all 20 good versions took over.** When a version exits, the program says "6 of 148 requests failed". The check can
follow only 142 of them and allows 3 more. The program's own records show that its number is right.
[Record](../../../../1.2.6-rollouts/daemon/rubrics/rollouts.csv)

- **Program:** `nca 1.2.12`, built from `ffa9b08fa`, SHA-256
  `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The commit of the check, `4b25a754e`, adds only files
  under `docs/testing`.
- **Machine:** one laptop with 16 CPUs, 23 GB and Docker 29.1.3 in WSL (kernel 6.18). Three containers with systemd are the
  machines, two of them serve HTTP. One run at a time, load below 8 at the start
  ([environment](assets/VROLL-002/environment.txt)).

The judge says 47 PASS, 1 FAIL and 1 NOT OBSERVED. The check has both sides in itself: six bad versions have to be stopped,
and 20 good ones have to pass.

## Six bad versions

| | GET failed | POST failed (limit) | From the old version, for 60 s | What the deploy says | The next good version |
| --- | ---: | ---: | ---: | --- | ---: |
| (a) 500 to all | 0 of 8,762 | 1 of 1,753 (10) | 7,200 of 7,200 | 5 of 5, 500 | 12.9 s |
| (b) 500 to 30% | 0 of 8,961 | 3 of 1,792 (10) | 7,200 of 7,200 | 7 of 20, 500 | 12.9 s |
| (c) closes the connection | 0 of 8,760 | 2 of 1,752 (10) | 7,200 of 7,200 | 5 of 5, closed without an answer | 12.9 s |
| (d) exits after 3 s | 0 of 9,070 | 0 of 1,814 (10) | 7,200 of 7,200 | **exited with code 1, 6 of 148** | 14.0 s |
| (e) never answers | 0 of 9,121 | 6 of 1,824 (15) | 7,200 of 7,200 | 6 of 6, no answer within 3 s | 13.4 s |
| (f) 500 after 5 s | 0 of 9,278 | 3 of 1,855 (10) | 7,200 of 7,200 | 12 of 389, 500 | 12.9 s |

In each case the three old containers kept running without a restart, exactly one event agrees with the deploy and the app's
status, and the bad version stayed declared.

## The rest

| | Wanted | Seen | On 1.2.6 |
| --- | --- | --- | --- |
| 8. Good versions with 10% of 500s, as many as the old one | 20 of 20 take over | **20 of 20**, in 11.6 to 12.2 s | 20 of 20 |
| 9. The leader killed 0.10 s after (a) is ready | (a) gets nothing 3 s after its first 500 | last request after **0.34 and 0.32 s** | 0.34, 0.32 s |
| 9. One ingress cut off from the controller, 0.12 s after | the same | last request after **0.66 and 0.48 s** | 0.67, 0.66 s |
| 10. A third version during the trial of (a) | old, then third | **2,779 of 2,779**, nothing left of (a) | 2,760 of 2,760 |

## The line that fails: (5) for the version that exits

The record asks that the status and one event "name the kind of failure and how many of how many requests broke". The check
compares this with the requests that reached a pod, and allows 3 more for those that find no pod
([EXPECTED](../../../../1.2.6-rollouts/daemon/helpers/VROLL-002/EXPECTED.md), number 4).

| | 1.2.6, on AWS | 1.2.11, here | 1.2.12, here |
| --- | --- | --- | --- |
| What the deploy says | 2 of 145 | **8 of 148** | **6 of 148** |
| Requests that reached a pod | 143 | 141 | 142 |
| The line | PASS | FAIL | FAIL |

- **The number is right.** 148 less 6 is 142, exactly the requests that the pods answered. Half a second later the two ingress
  machines together had 156 with 14 broken, which is 142 again.
- **Where the 6 come from.** The ingress machines found the pods closed 0.04 to 0.08 s before Docker reported the exit, and the
  program waits 0.5 s after an exit to count what broke with it. That wait is the same in 1.2.6, 1.2.11 and 1.2.12.
- **Visitors saw none of it.** The 6 were sent again to the old version, and no request of (d) failed.
- **Not known:** why more requests find no pod here than on the AWS machine.

The limit of the check was left as it is. [Both sequences](assets/VROLL-002/exit.txt).

**Raw:** the judge's output on [1.2.12](assets/VROLL-002/result-1.2.12.txt) and [1.2.11](assets/VROLL-002/result-1.2.11.txt).

## The run on 1.2.11

It ran once, for the line above: 44 PASS, 1 FAIL, 3 NOT OBSERVED. From 17:33 on, after case (d), another program used the
laptop. So (8) reached 19 good versions, one of them after 37.8 s, and the leader part of (9) did not run. These say nothing
about 1.2.11. All runs on 1.2.12 were over by then.

## Not observed

- **The control:** a build whose trial never fails. Its patch does not apply to this source any more. It held on
  [1.2.6](../../../../1.2.6-rollouts/daemon/evidence/VROLL-002-final.md).
- **k3s beside it.** Its image is not on this laptop. The record sets no limit for it.
- Real machines and a real network: the three machines share one kernel, one disk and one clock.

**Attempts:** 1 on 1.2.12, 1 on 1.2.11.

## Again

```bash
bash docs/testing/1.2.12/daemon/helpers/recheck/run.sh VROLL-002 NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker and 31 minutes. The exit code is 1 even if all else passes, because k3s is left out.
