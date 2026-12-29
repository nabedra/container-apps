# VSTEP-003 · PASS

First attempt, one run of 5 minutes, on `nca` 1.2.12 built from `ffa9b08fafbd8503a9463bea1ec1395dcbc9b2fd` of
`release/1.2.12`, SHA-256 `67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`, with the
[check](../../helpers/VSTEP-003/check.py) of `613bec39a`. **(5) rests on a [reading](#how-it-was-read) agreed before the
run. By the letter its last half does not hold:** 0.23 s after the command to go back returned, 4 new containers started.

Three machines, each a container with its own systemd, daemon and Docker, on one laptop, m1 and m2 ingress. One app
with 4 pods and a route, always declared as `Rollout.blue_green(keep="60s")`. 2,000 visitors with a cookie jar send 200
requests a second, a tenth of them `POST`, in turn over both ingress machines, through all of (1) to (6). The browser
with the link is curl with a cookie jar. [environment.txt](assets/VSTEP-003/environment.txt) has versions, times and load.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | New pods ready | 4 | **4**, 0.96 s after the deploy |
| 1 | Answers from them in the next 60 s, of 12,000 | 0 | **0**. By the pods' own logs no request reached them either |
| 2 | The link | redirects to the same address without the token | **303 to it**, on m1 and m2, also with a path and other parameters |
| 2 | That browser's next 100 requests, 50 at each ingress machine | 100 new | **100 new** |
| 2 | Requests with a wrong token, 5 kinds, as link and as cookie | version before | **100 of 100** |
| 3 | Requests with the link to a version that answers 500 | 20 of 20 get that 500 | **20 of 20**, with the app's own body |
| 3 | That rollout | stays | **at 0% with 4 ready pods** in all 120 reads of the status, until 30 s after them |
| 4 | Requests from 1 s after `promote` returned on | all new | **3,000 of 3,000**, and 14,933 of 14,933 in a second rollout |
| 5 | Requests from 1 s after `rollback` returned on, version before kept | all version before | **3,047 of 3,047** |
| 5 | The last answer of the new version, and the first start of a new container | answer first | **0.010 s and 0.226 s** after the return |
| 5 | Answers from then on until a new container was ready (0.871 s) | all by the 4 old containers | **172 of 172** |
| 6 | Failed requests without the link, of 48,527 | 0 | **0** |
| 7 | Requests with the token of a rollout that is over | no effect | **none in 120**: the answer everybody gets, no redirect, no cookie |
| 7 | Lines with a token in the journals and `/var/log` of the 3 machines | 0 | **0**, also with `NCA_LOG=trace` |

The commands were `nca app promote web` and `nca app rollback web`, typed on m1. They returned after 0.09 to 0.12 s. The
last request that got the other version began 0.004 and 0.008 s after `promote` returned, and 0.008 s after `rollback`.

(7) was asked 1 s after the way back and again once it was over, after a rollout that ended with everybody on the new
version, after a way back at 0%, and twice while the next rollout was at 0%. The search looked for the first 12 of
the 32 characters, and found the line with a token that was written into each journal at the end. `NCA_LOG=trace`
was set for a fourth rollout, after the visitors had left.

[result.json](assets/VSTEP-003/result.json) has every number, [browser.tsv](assets/VSTEP-003/browser.tsv) each request
with a token, [visitors.tsv](assets/VSTEP-003/visitors.tsv) the visitors by second,
[containers.tsv](assets/VSTEP-003/containers.tsv) and [pods.tsv](assets/VSTEP-003/pods.tsv) the containers and which pod
name is which. The `around-*.tsv.gz` have each request around the commands. The tokens are replaced by TOKEN1 to TOKEN4.

## Negative control

[The same check](assets/VSTEP-003/control) with a build that reads 0% as 1% ([control.diff](../../helpers/VSTEP-003/control.diff),
SHA-256 `047c84720cec7b16cab25c1490b41a6122bc1a6abe3a7f38daf2d9e595333160`, otherwise the same files) fails (1): the new
version gave **156 of 12,001** answers in the 60 s, to 26 of 2,000 visitors. The control ends there.

## How it was read

**(5) "at that moment no container was started for it".**

- The record: "every answer to a request that began 1 s after the command returned is from the version before, and at
  that moment no container was started for it."
- The [plan](../../../../../../plans/1.2.12/gradual-rollouts.md): "All requests go to the version before with the commit.
  Then the declaration is that revision again, and its pods are replaced through the 10-second trial, as any deploy."
- **By the letter:** at 1 s after the return 4 containers had started, 0.226, 0.228, 0.228 and 0.236 s after it. They
  were ready after 0.871 to 0.905 s, and gave 3 of some 25 answers between then and 1 s. So the sentence is false.
- **The reading:** the way back needs no new container. It fails if the new version still answers when the first new
  container starts, or if anything but the 4 containers from before the rollout answers until a new one is ready.
- As agreed, that second part was to count from 1 s after the return. **That stretch was empty,** because the new
  containers were ready before it began, so it shows nothing. What decides is the longer stretch from the last answer of
  the new version on, which the check also had before the run.
- "Until that new container is ready" is taken as the first of them that is ready, as they start together. Here it was
  also the one that started first.

**(7) "in no log".** Logs are the journals and `/var/log`. The token is in `raft.db`, `state.db` and `local.db` under
`/var/lib/nca`. That is what the cluster stores to know its rollout, not a log.

## Not observed

- A real browser, HTTPS (where the cookie is `Secure`) and HTTP/2.
- The link while a part of the visitors has the new version, and without a ready new pod.
- Whether the token shows up anywhere but in those logs and databases, such as in the app's own log.
- Real machines and a real network between them. Machines share one kernel, one disk and one clock here.

## Before the run

Two tries with `ee663e560` and shorter times, no attempts. After the first, the check waits 1 s before it asks (7) after a
way back: it had asked 10 ms after the return. After both, (5) got the reading above. The new judge of (5) was run
on the files of both tries, where it passed, and on changed copies with one answer of a new container too early, one of
the new version too late, or one old container taken as new. It failed all of those.

In the tries the new containers of the way back started later, 0.44 and 0.77 s after the return, on a busier laptop. No
other number differs clearly.

Right before the run, under the same lock, a try of (1) with 15 s showed that this build starts. The check did not
change after that.

## Again

```bash
python3 docs/testing/1.2.12/daemon/helpers/VSTEP-003/check.py NCA "$(mktemp -d)/run"
```

`NCA` is the program. It needs Docker, 5 minutes and a laptop with a load below 8. With a control build and `--control`
it takes 2 minutes.
