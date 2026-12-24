# VROLL-002: what is observed, and what counts as true

The row is in `../../rubrics/rollouts.csv`. Run: `scripts/aws/check run VROLL-002 --ref check/VROLL-002`
(one timed machine, about 50 minutes). `judge.py` prints one line per sentence: PASS, FAIL or NOT OBSERVED.
PASS of the record: every line PASS and the control line "held".

## Setup

| What | How |
|---|---|
| Machines | 3 containers with systemd and Docker on the test machine. One clock for load, pods, Docker events and the driver |
| Cluster for (1)-(8), (9) leader, (10) | 3 controllers; m1 and m2 are ingress |
| Cluster for (9) cut | m1 is the one controller; m2 and m3 are workers; m1 and m2 are ingress |
| App | `web`: 3 pods, route `web.test` (plain HTTP), health path `/health`. `app.py`: MODE says how it behaves, VERSION which deploy it is. Same image for all versions, so a new version is a change of environment |
| Bad versions | (a) 500 to every request, (b) 500 to 30%, (c) closes without an answer, (d) exits 3 s after its first ready check, (e) never answers, (f) 500 from 5 s after its first ready check. `/health` answers 200 in all of them |
| Load | `load.py`: 100 GET and 20 POST a second in all, alternating between the two ingress machines, on a schedule, kept connections, 10 s timeout, never repeated. Failed = no 200 with a version in it |
| What the pods saw | A bad version writes a line for every request: when, which ingress machine (header `X-Load-Ingress`), method |
| Before each bad version | The version before has served alone for 65 s |

## The sentences

| Line | Observed | True when |
|---|---|---|
| (1)a-f | Every GET sent from the bad deploy until the next good version has taken over | None failed |
| (2)a-f | Every POST of the same time | At most 10 failed, (e) at most 15 |
| (3)a-f | Every request sent in the 60 s that start 3 s (b: 5 s; d: 2 s after the first exit) after the first broken request | Each answered 200 by the old version |
| (4)a-f | `docker inspect` of the 3 old containers before the deploy and after the 60 s, and Docker's events between | All running, same start time and restart count, no die, kill, stop, restart or start |
| (5)a-f | After the 60 s: `GET /v3/deployments/{id}`, the app's status, all events since the deploy | Deploy `failed`; status `failed` with the kind of failure and "N of M requests"; exactly one event with both; 1 <= N <= M <= requests the bad pods got + 3 (not for d) |
| (6)a-f | `GET /v3/apps/web` | VERSION and MODE are the bad ones |
| (7)a-f | A good version deployed next | Within 90 s its deploy is `ready`, 5 s of answers are all its own, no other container of the app runs |
| (8) | App `flaky` (10% 500, own load of 100 GET and 20 POST): 20 new versions, one after the other | 20 of 20: deploy `ready`, the older containers gone, every answer from 0.5 to 3.5 s later is the new version's |
| (9)kill1, (9)kill2 | (a) deployed; the leader's daemon killed (`kill -9`, then stopped, 45 s down) within 1 s of the first request (a) gets | For each ingress machine: from 3 s after the first broken request it saw, no request of its reaches (a)'s pods, and all its requests of 60 s are answered 200 by the old version |
| (9)cut1, (9)cut2 | The same on the second cluster; m2 and m1 drop each other's packets within 1 s of the first request (a) gets through m2 | The same |
| (10) | (a) deployed; a third version deployed at (a)'s first broken request (on a product without a trial: 5 s after (a) got ready) | From 3 s after that every answer is the old or the third version's; no old container stops before the third has answered; the third takes over and its deploy is `ready`; no container of (a) is left |
| k3s | Same app and load on k3s v1.33.6 (Kubernetes' default rolling update), bad version (a) | Recorded: failed requests of the 60 s. No bound |
| Control | Case (a) on a build whose trial never fails | (1), (2) and (3) of (a) FAIL |

## Readings

Where the row leaves something open. For the orchestrator to settle before the counted run.

1. **The first broken request** is the first one a bad pod got and answered with 500 or closed. For (e) a
   request breaks 3 s after the pod got it, so (3) starts 6 s after its arrival. For (d) it is the first
   `die` of a container of the new version, as the row says.
2. **"Every answer for 60 s"** of (3) and (9): by the time the request was sent. A request sent before the
   window may still be answered by the new version inside it; it counts under (1) and (2). The number of
   such answers is printed.
3. **The span of (1) and (2)** ends when the next good version has taken over, not after 60 s.
4. **(5) "how many of how many"** is asked of all six, also (d). "Exactly one event" is one among all events
   of all types that names the kind and the counts. The words for each kind are in `KIND` in `judge.py`.
5. **"The first second of the trial"** of (9) is the first second after the new version gets its first
   request. The killed leader is whichever machine leads (m1, an ingress machine, as made).
6. **"Cut off from every controller"** of (9) needs an ingress machine that is no controller, hence the
   second cluster with one controller.
7. **"In the middle of the trial"** of (10): (a) breaks at once, so its trial is over after about a second.
   The third version is deployed at the first broken request, while the trial still runs.
8. **"Takes over"** in (7) and (8) includes that the deploy reads `ready`.

A line is NOT OBSERVED, and the record no PASS, when the load sent less than 95% of its rate in the time
judged, no request broke at a bad version, or a fault did not land in the first second.

## To fill in once `origin/rollouts/trial` exists

- `control.patch` here (the trial never fails) and the `build: control` line in `aws.sh`.
- `KIND` and, if the words differ, `COUNTS` in `judge.py`, from the messages the daemon writes.
- Anything the design changes about where the reason is read (status, deployment or event).
