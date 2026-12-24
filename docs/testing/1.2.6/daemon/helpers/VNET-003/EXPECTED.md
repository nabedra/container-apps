# VNET-003 on 1.2.6

Use the frozen [VNET-003 row](../../../../1.2.0/daemon/rubrics/networking.csv) and the
[1.2.0 evidence](../../../../1.2.0/daemon/evidence/networking/VNET-003.md). The
[1.2.6 rollout plan](../../../../1.2.6-rollouts/README.md) calls for this recheck on the
integrated candidate.

The timed AWS runner uses three systemd machine containers, with ingress on m1 and m2
only. The fixture checks that all three machines are active. It pulls the same Python image
into every machine before deploying anything and records the image digest. The root
replica, three API replicas and all three surge replicas can fit within one machine's 2 CPUs
and 3 GiB at the declared 0.15 CPU and 32 MiB per replica. The check uses the original
Python backend and fixed app declarations.

| Result | Observation required for PASS |
| --- | --- |
| 1 | Each ingress answers 20 requests for each of five paths. All 200 report the expected role and original path. The root app handles /, /about and /apix. The API app handles /api and /api/v1/items. An unconfigured domain gets an HTTP error on both ingresses. All 20 connection attempts on m3 are refused, and its local port 80 listener inventory is empty. |
| 2 | For each of three scale-three rollouts, both ingresses receive requests scheduled every 20 ms, starting before the deploy and continuing through readiness, retirement of the previous containers and three seconds afterward. Both ingresses answer for both releases with zero failures. A sender at least one request interval late leaves the rate unobserved, with the delay recorded. |
| 3 | Set the readiness marker on one of the three API containers. Observe its HTTP 503 readiness probe, withdrawal and unchanged container start time and restart count. From 20 s after the marker until the liveness marker, neither ingress sends any new request to that backend. There must be at least 35 samples per ingress within that window. Then capture its HTTP 503 liveness probe and a different process start for the same slot, with readiness restored. |
| 4 | Deploy three replicas of the same cached image with perpetual HTTP 503 readiness. Observe the placement and failed readiness of the new generation, which cannot report ready. The terminal deployment state is failed within 630 s of the first new pod's placement. Exactly the same three old pods stay ready and running, all sampled API requests return release 3, and both the stored declaration and most recent history entry still identify the bad revision. |
| 5 | The closed per-request gzip trace identifies the ingress, request timing, result and backend of each successful response. It contains samples from both ingresses for the path matrix, domain check, all three rollouts, health faults, bad revision and control. The stage trace records counts and per-backend replies for the continuous streams. |
| 6 | After both ingresses answer for the healthy API release, stop the API app and verify no ready API pods and no running API containers on any machine. All 20 requests to each ingress now fail. The separate root route still answers on both ingresses, showing that the control removed the healthy API backends. |

The [v3 health and rollout rules](../../../../../api/v3.md#health-checks) define the
release deadline as ten minutes from pod placement. The check keeps the frozen 30 s
allowance and logs time from both placement and deploy. The same rules define liveness
replacement as a new container process, which may reuse its allocation. The 95 s
replacement wait covers three 10 s liveness checks, the 20 s traffic withdrawal period,
a restart and readiness. Retirement is checked by both allocation generation and actual
running containers before the rollout stream ends.

From the shared AWS tool clone, run the pushed, approved integrated ref once:

    scripts/aws/check run VNET-003 --ref "$INTEGRATED_CHECK_REF"

The timed machine is m7i.2xlarge. The tool has 40 minutes for setup and the check. The
10-minute unready deployment sets the lower bound. Keep the candidate SHA, binary digest,
stages and per-request trace for evidence. A failed sentence or missing observation makes
the check exit nonzero. The stop control uses the same candidate and cluster after the
positive scenarios.
