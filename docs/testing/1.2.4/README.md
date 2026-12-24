# 1.2.4: readings, attempts and what is open

Verdicts are in [daemon/STATUS.md](daemon/STATUS.md). This page holds what the orchestrator decided while the records were checked, so that nobody has to guess later.

## Readings

Each was fixed before the run it applies to, unless it says otherwise.

| Record | The record says | Reading | Why |
|---|---|---|---|
| VSTART-001 | "nothing else running on the laptop" | Nothing of this run: no compiler and no other cluster of this run. Clusters of other sessions are recorded with their CPU use | The laptop is shared; the first run, beside a compiler, was not used for the verdict |
| VUPD-001 | "a deploy every 5 s ... its pods become Ready" | The deploys rotate over 5 apps of one pod, so each app is deployed every 25 s; a pod is Ready within 60 s of its deploy. The client's endpoint is a follower that restarts under it | A rolling update holds a new pod healthy for 10 s, so one app deployed every 5 s could never show a Ready pod, update or not |
| VUPD-002 | "a build in which only the check interval is patched to 60 s" and "then release C ... is installed the same way" | Releases A, B and C of part 2 all carry the 60 s patch | A cluster that moved to an unpatched B checks once a day and could not install C within the record's 10 minutes: the two sentences cannot both hold as written |
| VUPD-003 | case (6): "a correctly signed release ... of the same version" with "the status and an event name the case's reason" | For the same version the reason named is that the cluster is up to date; nothing is downloaded | That is the reason. Settled by the tester before the run and accepted afterwards |
| VUPD-004 | "(zero failed requests, every deploy succeeds within 10 s)" | A deploy succeeds when its call returns success. Readiness is VUPD-001's sentence | The text. In scenario (2), while one machine was silent for 2 minutes, 12 of 73 deploys were not Ready before the next deploy of the same app replaced them; the control showed the same 12 |
| VUPD-004 | scenario (2): "a release B2 whose daemon starts but hangs before joining: same observations", among them "names ... that the new version did not start" | The reason must say that the new version did not become a working member. The product says it "started but was not an active member of the cluster within 2 minutes" | The record describes a daemon that starts; "did not start" cannot be meant literally there |
| VUPD-004 | "deploys keep succeeding" | Observed at a controller that is not the one failing | A client whose only endpoint is a daemon that is down cannot deploy, with or without an update |
| VUPD-005 | (d) "within the first second of the new version's start" | One kill, at most 1 s after the new process appears | Three exits before the new version confirms make the guard go back, which is VUPD-004's scenario |

## Attempts

| Record | Used | How |
|---|---|---|
| VSTART-001 | 2 of 2 | The check was run again on a quiet laptop (1). A fix round aimed at the slow tail, then its check (2). On the commit that ships it had no check of its own: its samples were taken during VFAST-001's check |
| VUPD-001 | 1 of 2 | The first tester was cut off after a complete run that was never written up; the tester that took over ran the check again. Both runs showed every sentence true |
| VUPD-002, VUPD-003 | 0 of 2 | |
| VUPD-004 | 1 of 2 | On the commit that ships, scenario (1) was run once more on a GitHub runner, to diagnose the requests that failed on a busy laptop |
| VUPD-005 | 2 of 2 | As VUPD-001 (1). The fix of the ingress, then its check (2) |
| VNET-004 | 0 of 2 | Checked on GitHub runners |

The check of every record on the commit that ships (`release/1.2.5` at `982a4fc9`, 2026-12-23) is a check of a new commit and used no attempt by itself. What was decided there is in [the readings of 1.2.5](../1.2.5/READINGS.md): VSTART-001's verdict from VFAST-001's run, VUPD-004's scenario (1), and that in VUPD-005 (f) the killed leader led again.

## VSTART-001 in numbers

| Run | Build | p50 | p95 | Over 1.000 s of 210 | Control on 1.2.3, p95 |
|---|---|---|---|---|---|
| 1, a compiler running beside it | `7844ffaf` | 0.684 s | 0.968 s | 7 | 3.219 s |
| 2, quiet | `12af2d56` | 0.676 s | 1.055 s | 16 | 2.975 s |
| 3, quiet, the fix round's build | `da12b62c`, not merged | 0.797 s | 1.180 s | 71 | 2.893 s |
| 4, a busy laptop (load 7 to 22), judges nothing | 1.2.5 at `982a4fc9` | 0.713 s | 5.716 s | 74 | 3.935 s |
| 5, quiet, the commit that ships | 1.2.5 at `982a4fc9` | 0.259 s | 0.308 s | 0 | 2.821 s |

The fix round (branch `start/tail`) removed waits for the disk. It did not bring the bound, and a review found that one of its changes can leave, after a power loss, a snapshot file older than its record. It is not merged. Docker's own time between creating and starting a container is about 0.44 s of each start on these machines.

## Decided along the way

- The source of releases may redirect to `*.githubusercontent.com` only, because GitHub serves release files from there.
- A cluster may hold three versions for a moment when a stopped update is followed by a third release.
- `update.stopped` has no machine when a release is refused before any machine moved.
- The Caddy image is pinned at 2.11.3 (PR #580). Later versions drop request headers with an underscore (2.11.4) and cut bodies that stall for a minute (2.11.6); 2.11.3 lacks the security fixes after it. Which version to pin is the owner's decision.

## Found and not fixed

- The version a downloaded binary reports is not compared with the signed version before it is installed (`daemon/src/update/machine.rs`). A release signed with the wrong version number would be installed and then refused by its peers.
- `release.json` has no expiry: a source can keep offering an older signed release that is still newer than the cluster.
- A failure stays in the update status after a later refusal that names no version.
- An app with more than 74 ready pods gets traffic on only 74 of them (the pod list is cut to fit one DNS answer).
- Every `nca update` with nothing to do writes an `update.stopped` event.
- `POST /v3/update:start` and a deploy of `Updates` write no audit line.
- The `ci` workflow's `test` job fails five tests on this branch; the cause is being looked for.

## Not exercised

The real release source on GitHub and the real signing key, a real 24-hour interval, arm64, a power cut (kills were `kill -9` and `docker kill`), and an update of more than 5 machines.
