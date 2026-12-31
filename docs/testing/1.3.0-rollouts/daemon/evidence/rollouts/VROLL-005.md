# VROLL-005 on 1.3.0

**FAIL**, 2026-12-30, on the first attempt: 40 sentences PASS, 22 FAIL, 0 NOT OBSERVED ([output](assets/VROLL-005/result.txt)).
Both gaps are real, in every deploy that asked for them: 25 of 25 bad versions took over in (f) to (j). In an app with a volume the
old version came back by itself in 0 of 6 deploys. Versions that cannot start, the silent version of (e) and every good version did
what the record asks. [Record](../../rubrics/rollouts.csv), [how it is read](../../helpers/VROLL-005/EXPECTED.md).

- **Program:** `nca 1.3.0`, release build of `0239f2445`, SHA-256 `342e3f8ee4c4c1325457501faff9032e9c3860f92e1abde4d50189ec8284dc10`.
  The daemon's sources are those of the final product commit `18ad54a4c`.
- **Control:** the same commit with [control.patch](../../../../1.2.12-rollouts/daemon/helpers/VROLL-003/control.patch), SHA-256
  `85f423a77a019eec45f0cdccdfe1b023693eaafad7166f19c7f2244d1d3df917`.
- **Check:** frozen in `613b46030` before the run.
- **Machine:** one laptop with 16 CPUs and Docker in WSL. Three containers with systemd are the machines, two of them the ingress.
  11:44 to 12:09 UTC, load 0.42 at the start ([environment](assets/VROLL-005/environment.txt)). 117,693 requests, 75 deploys, no
  packet dropped.

## The two gaps

Each case had 5 deploys. All 5 counted, none was repeated.

| | The new version | In the minute before, at each ingress machine | Took over | It broke | GET failed | POST failed |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| (e) | never answers | 600 requests, all within 1 s | **0 of 5** | 58 of 58 | 0 of 6,980 | 10 of 1,741 |
| (f) | never answers | one answer after 2.0 s | **5 of 5** | 989 of 989 | 1,388 of 3,595 | 343 of 896 |
| (g) | never answers | one refused connection | **5 of 5** | 977 of 977 | 1,385 of 3,596 | 347 of 901 |
| (h) | never answers | 2 to 11 answers after 4.0 s | **5 of 5** | 996 of 996 | 1,498 of 3,757 | 381 of 940 |
| (i) | 500 to all, 2 requests a second | 60 requests, all good | **5 of 5** | 131 of 131 | 122 of 337 | 30 of 85 |
| (j) | 500 to all, one every 2 s | 15 requests, all good | **5 of 5** | 37 of 37 | 27 of 83 | 8 of 23 |

- **(e)** ended as failed 5.3 to 5.5 s after its pods were ready, "the new version failed 5 of 5 requests (no answer within 3 s)".
- **(f) to (j)** took over 11.6 to 15.4 s after their pods were ready. All 75 old containers were stopped, deploy and status read
  `ready`, and nothing named a problem. Until the next good version 39% of the requests of (f) to (h) failed.
- **(f), (g):** the packets show the slow answer 25.3 to 25.7 s before the deploy and the refused connection 24.6 to 24.9 s before,
  exactly one at each ingress machine and nothing else out of 1,202 requests a minute.
- **Cause of (f) to (h), in `daemon/src/ingress/trial.rs`:** silence counts as broken only while the old version is `quick`, and one
  answer over 1 s or one failed connection ends that for 60 s (`QUICK`, `REMEMBERED`).
- **Cause of (i) and (j):** a version fails with 3 broken requests or more (`ENOUGH`). Until it has answered one well it gets only every
  tenth request at each machine (`takes`). By the packets that was one request at each machine in its 10 seconds, in all 10 deploys.
  Two broke, the trial ended, and from then on it got everything.

## An app with a volume

One pod, a `local` volume, 10 requests a second, 3 deploys each.

| | (l) exits at start | (m) 500 to every request |
| --- | ---: | ---: |
| The old version back by itself within 60 s | **0 of 3** | **0 of 3** |
| Good answers from 60 s after the first trouble until the check gave up, 5 min after the call | 0 of 7,138 | 0 of 7,148 |
| The deploy | failed after 13.8 s, "crash-looping: container exited with code 3" | **`ready`** after 2.0 to 3.1 s |
| What brought it back | `:rollback`, 3 of 3, in 2.0 to 2.6 s | `:rollback`, 3 of 3, in 3.6 s |
| The file of the old version | still there, 3 of 3 | still there, 3 of 3 |

The app was down from the moment of the call, because the old pod stops first. [v3.md](../../../../../api/v3.md#rollouts) says so
too: "there is no old pod to go back to and no trial". The record asks for more than the program promises today.

## What passed

| | Seen |
| --- | --- |
| (a) another port | 0 of 6,869 requests failed. Failed after 604.6 s, "waiting for the readiness check" |
| (b) exits at start | 0 of 918. Failed after 12.2 s, "exited with code 3" |
| (c) an image that lost a layer | 0 of 6,837. Failed after 600.5 s, "pull failed … unexpected EOF" |
| An image name that does not exist | Refused at the call with 400, "image … was not found". The app read the same afterwards |
| (d) 1 TiB of memory | 0 of 6,979. `pending` for 11 min, "no machine has room: needs 0.05 CPU, 1Ti memory" |
| (a) to (e), old containers | 0 of 27 stopped or restarted, and every answer in the window came from the old version |
| (5) the next good version, in all judged cases | 40 of 40 took over |
| (6) one answer in ten after 4 s | 10 of 10 took over, 14.1 to 14.9 s after ready (limit 60) |
| (7) one answer in ten is 500 | 10 of 10, 12.0 to 12.9 s |
| (8) no request at all | 3 of 3, 12.1 to 12.3 s |

## Recorded without a bound

- **(k), 6 visitors a minute:** 5 of 5 versions that answer 500 to all took over. One request reached each of them in its 10 seconds.
- **A good version at one request every 2 s** took over after 12.0, 12.4 and 12.5 s.
- **A good update of the app with a volume:** no version answered for 1.2 to 1.4 s with an image that is there, and for 3.5 s with
  one of 200 MB. The registry is on the same computer, so a real download takes longer. The old pod stops before the download.

## The controls

- **The build that stops the old containers at once** fails (1) and (3) in all three cases ([output](assets/VROLL-005/control-result.txt)).
  It stopped 3 of 3 old containers, the first 0.10 to 0.12 s after a new one started. GET failed: (b) 103 of 710, (e) 268 of 605,
  (i) 35 of 60.
- **Wrong numbers for the judge: 346 of 347 were seen, so this control did not hold as frozen**
  ([output](assets/VROLL-005/others.txt)). On files of a program without the gaps all 219 were. On this run 127 of 128.
- **The one it missed:** 6 failed POST in the last deploy of (j). That deploy had only 4 POST, so 6 could not be written into it. With
  two of its GET renamed to POST the same judge says FAIL (done by hand, after the run).
- **What follows:** (2) is PASS for (j) and says nothing there. No deploy of (j) had more than 5 POST, which is the limit. (j) fails by
  (1), (3) and (4) anyway. Nothing in the check was changed after the run.

## Other work on the computer

Compilers were looked for every 5 s from 11:59 UTC on: none until the end of the run, and none during the control. Before 11:59
nobody looked. The run held the lock of all heavy work the whole time, and two other copies of the repository were made at 11:58:32.

## Not observed

- Real machines and a real network: the three machines share one kernel, one disk and one clock.
- `persistent` volumes, and an app with a volume and more than one pod.
- HTTPS, connections that stay open, and an ingress machine that is lost during the trial.
- How often a slow answer or a refused connection comes in the minute before a real deploy.

**Attempts:** 1 of 2.

**Raw:** [every failed request](assets/VROLL-005/failed.tsv.xz), [the requests of each second](assets/VROLL-005/seconds.tsv.xz),
[deploys](assets/VROLL-005/deploys.jsonl.xz), [Docker's events](assets/VROLL-005/events.jsonl.xz) and
[what the pods said](assets/VROLL-005/pods.jsonl.xz). The good requests and the packets, 21 MB, are not in the repository.

## Again

```bash
docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-005/run.sh NCA OUT product
docs/testing/1.3.0-rollouts/daemon/helpers/VROLL-005/run.sh CONTROL OUT2 control
```

`OUT` and `OUT2` are new directories. 25 and 4 minutes, on a quiet computer with Docker.
