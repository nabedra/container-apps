# VROLL-002: what is observed, and what counts as true

The row is in `../../rubrics/rollouts.csv`. Run: `scripts/aws/check run VROLL-002 --ref check/VROLL-002`
(one timed m7i.2xlarge, about 50 minutes, with a 100-minute limit). `judge.py` prints a result for each sentence and for the k3s measurement: PASS, FAIL or NOT OBSERVED.
PASS of the record: every line PASS and the control line "held".

## Setup

| What | How |
|---|---|
| Machines | 3 containers with systemd and Docker on the test machine. One clock for load, pods, Docker events and the driver |
| Cluster for (1)-(8), (9) leader, (10) | 3 controllers; m1 and m2 are ingress |
| Cluster for (9) cut | m1 is the one controller; m2 and m3 are workers; m1 and m2 are ingress |
| App | `web`: 3 pods, route `web.test` (plain HTTP), health path `/health`. `app.py`: MODE says how it behaves, VERSION which deploy it is. Same image for all versions, so a new version is a change of environment |
| Bad versions | (a) 500 to every request, (b) 500 to 30%, (c) closes without an answer, (d) exits 3 s after its first ready check, (e) never answers, (f) 500 from 5 s after its first ready check. `/health` answers 200 in all of them |
| Load | `load.py`: 100 GET and 20 POST a second, shared evenly between the two ingress machines, on a schedule, kept connections, 10 s timeout, never repeated. Failed = no 200 with a version in it |
| What the pods saw | A bad version writes a line for every request: when, which ingress machine (header `X-Load-Ingress`), method |
| Before each bad version | The version before has served alone for 65 s |

## The sentences

| Line | Observed | True when |
|---|---|---|
| (1)a-f | Every GET sent from the bad deploy until the next good version has taken over | None failed |
| (2)a-f | Every POST of the same time | At most 10 failed, (e) at most 15 |
| (3)a-f | Every request sent in the 60 s that start 3 s (b: 5 s; d: 2 s after the first exit) after the first broken request | Each answered 200 by the old version |
| (4)a-f | `docker inspect` of the 3 old containers before the deploy and after the 60 s, and Docker's events between | All running, same start time and restart count, no die, kill, stop, restart or start |
| (5)a-f | After the 60 s: `GET /v3/deployments/{id}`, the app's status, all events since the deploy | Deploy and status `failed`; status, deploy and exactly one `app.degraded` event for this generation agree on kind and counts, with counts checked against upstream requests |
| (6)a-f | `GET /v3/apps/web` | VERSION and MODE are the bad ones |
| (7)a-f | A good version deployed next | Within 90 s its deploy is `ready`, 5 s of answers are all its own, no other container of the app runs |
| (8) | App `flaky` (10% 500, own load of 100 GET and 20 POST): 20 new versions, one after the other | 20 of 20: deploy `ready`, the older containers gone, every answer from 0.5 to 3.5 s later is the new version's |
| (9)kill1, (9)kill2 | (a) deployed; the leader's daemon killed (`kill -9`, then stopped, 45 s down) within 1 s of the startup probe, after a ready (a) pod got its first request | For each ingress machine: from 3 s after the first broken request it saw, no request of its reaches (a)'s pods, and all its requests of 60 s are answered 200 by the old version |
| (9)cut1, (9)cut2 | The same on the second cluster; m2 and m1 drop each other's packets within 1 s of the startup probe, after a ready (a) pod got its first request through m2 | The same, after proving the cut with bidirectional peer probes and drop counters |
| (10) | (a) deployed; a third version submitted at (a)'s first broken request | Its `app.updated` event identifies the commit and the deploy reply bounds its time before (a) ended. From that commit, every request answers from the old or third version. No old container stops before the third has answered. The third takes over and its deploy is `ready`. No container of (a) is left |
| k3s | Same app and load on k3s v1.33.6 (Kubernetes' default rolling update), bad version (a) | Recorded: failed requests of the 60 s. No bound |
| Control | Case (a) on a build whose trial never fails | (1), (2) and (3) of (a) FAIL |

## Readings

1. **First broken request.** For (a), (b), (c) and (f), use the first request that a ready pod records as
   500 or closed. In (e), the test pod records a silent request on receipt of its complete HTTP request.
   Count three seconds from there, after verifying the previous minute of old-version replies on both ingresses
   all arrived within one second. In (d), use the first Docker exit of a new container, checking its time
   against that container's readiness probe. The 60-second windows keep the frozen delays.
2. **Every answer for 60 s.** The window uses the request's send time. An earlier request is still in (1)
   and (2) when applicable. A response head that arrives inside the window from an earlier request also fails the
   assertion if it comes from another version or lacks a version. Record the status and version
   where available even if the body never completes.
3. **Request totals.** Count all observed failures in (1) and (2) until the recovery version takes over.
   Every measured window needs at least 95% of the prescribed GET and POST rate on each ingress. POST start
   times shift by 20 ms on alternate periods so the trial's deterministic sampling sees both methods.
4. **Failure reason.** The deploy, status and one `app.degraded` event must agree on the failure kind and
   counts for the same app generation. Counts must fit the upstream observations, with the original allowance
   of three requests for connection failures unseen by the pod. Rule (d) permits zero broken requests when
   the container exit triggers rejection and still requires a positive total and both numbers.
5. **Fault in the first second.** Keep the earlier of the two successful `/health?probe=ready` probes as the clock.
   The first is startup and the second is readiness. Require that a trial request has already
   reached the new version and record both probe times, the routed request and both bounds of
   the fault call. In (d) and (f), start the pod timer at the readiness probe. The signal must
   target the elected daemon's observed PID. The service must stay down for at least 45 seconds
   while another controller takes over.
6. **Cut from every controller.** Require the second cluster to have a single voter and install both packet
   drops in one transaction on m2. The real peer port must accept TCP connections both ways before the cut and
   time out both ways immediately after it and after the observation window. Both drop counters must increase
   during the window. Require evidence that ingress 2 still tried the new version after the cut. For each
   ingress, begin its observation three seconds after its own first 500.
7. **Third deploy during the trial.** Submit on the first 500 and match the generation's committed
   `app.updated` event to the deploy request. The successful reply must precede any failure event
   and the first ingress's third 500, the earliest possible statistical rejection in (a). These
   timestamps provide a conservative bound on the
   active trial. Report a missed window as NOT OBSERVED. Assess serving and container retirement from the
   commit, with the old containers retained at least until the third version answers.
8. **Takes over.** The deploy reads `ready`, the answers are from its new version, and no older container
   is serving. In (8), the deliberate 500s from the new version also count as its answers.
9. **Control and comparison.** `control.patch` prevents request verdicts and exit verdicts from failing
   the trial. It keeps trial routing, counting, retries and normal completion. Record the deployment
   state, whether all three (a) pods are running, any rejection event and direct 500 replies from both
   methods. The control passes its check when all three specified assertions for (a) fail. The k3s leg must record the
   60-second sample with the bad version reached and the required load, regardless of the number of failures.

No counted run has been performed with this helper. The previous old-product smoke used shortened windows
and proved neither the partition nor the control.
