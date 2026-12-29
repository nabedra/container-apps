# VSTEP-006 · PASS

One official run, on the release build of `ffa9b08fa` (`release/1.2.12`), sha256
`67cc0ab08277a47509c333392b6ae950f4ef4e74b84affb6e064fec1a3831f69`. The [check](../../helpers/VSTEP-006/check.py) is
that of `5bb628e7e`. Laptop, WSL, a load of 1.2 before and 1.2 after, with no other cluster and no build
([environment.txt](assets/VSTEP-006/environment.txt)).

3 machines, m1 and m2 ingress. Each part of the check has an app of its own with 4 pods, a route, steps 5, 20 and 50 that
wait for a command, and 2,000 visitors with a cookie jar at 200 `GET` a second, half to each ingress machine. All versions
declare the same steps. Every request was recorded: **151,412, of which 0 failed**.

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Visitors with the new version for 180 s without a command | 5% (3-7%) | **4.8%** in each of 18 rounds of 10 s, no visitor changed, 719 reads of the status say 5, no event |
| 2 | The next step: the last request that got the version of the old share | 2 s after the command | **0.02 s**, then 18.0% (17-23%) |
| 2 | `--to 35` with steps of 30 s | 31-39% for 90 s | **34.5%** in each of 9 rounds, no visitor changed, 360 reads say 35 |
| 2 | The next command | 50% (46-54%) | **49.1%** |
| 2 | `--to 10` | 7-13% | **10.2%**, for 40 s |
| 2 | `--to 100` | the rollout finishes | the deployment is **ready**, every visitor has version 2 |
| 3 | Answers of another version to requests from 1 s after the return on, at 5% | 0 | **0** of 2,893 |
| 3 | the same at 50% | 0 | **0** of 2,903 |
| 3 | the same while the version before is kept | 0 | **0** of 2,895 |
| 3 | the same after a rollout that failed by itself | 0 | **0** of 2,886 |
| 3 | Declaration and image that the cluster returns, in all four | those of version 1 | **the same**, right after the return and at the end |
| 3 | Failed requests, in all four | 0 | **0** of 31,870 |
| 4 | After `keep`: the last request that version 1 did not answer | 30 s after the command | **2.9 s**, no step in the status and no event of one |
| 5 | Back from version 2 when version 3 in between had failed | version 1 | **version 1**, its declaration and its image |
| 6 | Two commands from the same share, at most 0.3 ms apart, 10 times | one moves it, one conflict | **10 of 10**: `200` and `409`, and one change from 5 to 20 |
| 7 | To go on without a rollout, back without an earlier version | conflict, nothing changes | **`409`** and **`409`**. Declaration, history, pods, containers, the app's events and the cluster's revision stay |
| 8 | A new list 10, 30, 60 at 20% | the share stays, no pod starts | **18.0%** before and after, **0** pods started or stopped |
| 8 | The two commands after it | 30, then 60 | **30** (28.4%), then **60** (60.7%) |

In (3) the last request that another version answered began 0.012 s before the return at 5%, 0.013 s after it at 50%, 0.013 s
after it while the version was kept, and 0.037 s before it after the failure.
[result.json](assets/VSTEP-006/result.json) has every number. For each part there is what its visitors got in each second
(`*-visitors.tsv`), each change of the status (`*-status.tsv`), its commands with their answers, events, history and
declarations (`*.json`), and for (3) each request around the command (`*-around.tsv.gz`). The preview tokens are taken out.

## Negative control

The same check with a build whose rollback is a rollout like any other ([control.diff](../../helpers/VSTEP-006/control.diff)),
sha256 `f8591befdd23d260952dad51789417fe3c4416bc7187f4c164c87b05adb10f07`. It was built from `8a55de086`, whose `daemon/` is
that of `ee663e560`, and not from the final commit. `daemon/src/state/deploy.rs`, the one file that the diff changes, is the
same in `ffa9b08fa`. It **fails (3)**:

| Way back | Answers of version 2 from 1 s after the return on |
| --- | --- |
| at 5% | 11,750 of 12,444 |
| at 50% | 11,729 of 12,440 |
| while the version before is kept | 11,922 of 12,464 |
| after a rollout that failed by itself | 0 of 12,459 |

Version 1 stays at its first step in all four, and the deployment does not end in the 60 s that the check waits. In the
last one the visitors notice nothing, because after a failure version 1 already serves everybody. The numbers are in
[control/](assets/VSTEP-006/control/result.json).

## How it was read

- The record gives bounds for 35 and 10. Those for 5, 20 and 50 are of VSTEP-001. 30 and 60 have 4 points to each side, as
  35 and 50 do.
- (2) gives 2 s only for the next step. `--to 35` first starts the second pod that this share needs, and was in effect after
  0.87 s. That is reported and not judged. The version before had its last request 0.86 s after `--to 100`.
- (8) says that a new list "starts no pod". The plan says that a step runs as many new pods as the *next* share needs. Both
  hold for a list whose next share needs no more pods than there are, as 30 after 20 (2 of 4), and that is what was judged.
  A next share that needs more pods starts them first. Seen once and not judged: with the list 60 at 20% a third pod started
  after 0.17 s and was ready after 0.74 s. Until the command the share stayed at 20% (19.1% of the visitors). The command was
  in effect after 0.02 s (60.5%).
- (3) and (4) name no method, so the visitors send `GET`. One that breaks at the new version is sent once more, to the version
  before, so the 8 requests that version 3 broke in (3) did not fail. VSTEP-004 counts `POST`.
- (6) sends both commands with `from: 5` to two different machines. The first time 5% is the step itself, and the other nine
  times it was set with `to: 5`.
- The commands in the app with steps of 30 s and the ways back of (4) and (5) went through the command line on m1, the
  others through the API.
- Images are on every machine before the run, so 30 s in (4) hold no pull.

## Not observed

- A way back while a machine is down or the leader changes. VSTEP-008 is about the rollout in that case.
- `rollback` with a revision, HTTP/2, HTTPS, and clients that keep no cookies.

## Again

```bash
cd docs/testing/1.2.12/daemon/helpers/VSTEP-006
flock -o ~/nca1212.lock python3 check.py NCA "$(mktemp -d)/out"
flock -o ~/nca1212.lock python3 check.py NCA_CONTROL "$(mktemp -d)/out" --name v006control --only back5 back50 backkept backfailed
```

The first took 13 min 44 s and the second 6 min 21 s. `--try` runs all of it with short waits. Such a try on `ee663e560`,
under a load of 5 to 31, gave the same but slower: 1.4 s for `--to 35`, and 3.2 to 7.6 s for (4) and (5).
