# VROLL-001 reading and evidence

Run with `scripts/aws/check run VROLL-001 --ref check/VROLL-001` after the branch contains the assigned product commit, or use the designated integrated check ref. The timed AWS box is one `m7i.2xlarge`. The two sides of the rehearsal took about 10 minutes on the machine, against a 45-minute limit. `aws.sh` runs all seven criteria on the product and on the release build of 1.2.5 from `5deee38c9`. It exits successfully only if all product criteria pass and the control fails both (1) and (6). Keep the two control results visible independently.

## The control discrepancy

The [frozen row](../../rubrics/rollouts.csv) requires a one-pod app with a local volume to answer again within 1 s of readiness in (6). It also requires the 1.2.5 release build to fail both (1) and (6). In [1.2.5's allocation code](https://github.com/nabedra/nabedra-container-apps/blob/5deee38c9/daemon/src/state/alloc.rs#L846-L850), `pod.replicas >= 2 && generation > 1` guards `hold_traffic`. The guard is also present at [30f96d2e9](https://github.com/nabedra/nabedra-container-apps/blob/30f96d2e9/daemon/src/state/alloc.rs#L846-L850). That hold does not apply to the prescribed one-pod fixture.

In the saved old-product rehearsal (`.run/try2/VROLL-001/files/out/control`), `version.txt` reported `nca 1.2.5` and SHA-256 `963fdb31d44f769350f47ca3b09485e07d525cefb509152490ffa4e54580485a`. The raw request and probe logs show (1) failed at a median of 10.156 s, while (6) met the limit in all three deploys at 0.063, 0.041 and 0.086 s. The control failed as a whole because (6) passed. This was an uncounted rehearsal. Keep the 1.2.5 build, exact one-pod volume workload and both original failure requirements. Repeating this result prevents a PASS even if the new build meets all seven criteria.

## The setup

| The row says | Here |
| --- | --- |
| 3 machines, 2 of them ingress | Containers with systemd on one AWS machine, all controllers. `m1` (`nca setup`) and `m2` (`join --ingress`) run ingress. |
| An app with 3 pods and a route | `roll`, `v.test`, plain HTTP. Each pod answers with its image and slot. The signal handler stops accepting new connections at SIGTERM and exits after draining for 1 s. |
| Both images present | Pull both digests on all three machines before deploying. |
| 50 requests a second to each ingress machine | Schedule load independently on each ingress. Alternate requests that may reuse a connection with new connections. Allow 5 s for each response. The volume app gets the same load on its route. |
| Seven deploys alternate | After the first deploy of image `a`: b, a, b, a, b, a, b. Allow 15 s after the last ready probe and wait for old containers to stop before the next change, up to 90 s. |
| One more deploy, second and third pod 5 s later | Deploy image `a` with /health returning 503 for 5 s after process start in every slot but the lowest. The measured readiness times show the delay that actually occurred. |
| A one-pod app with a local volume | `vol`, `vol.test`, one 64 MiB local volume. Three deploys (b, a, b) after establishing the route. |

One kernel clock timestamps the load, pod probes and container events. `load.tsv.gz` records every request's start, end, status, version, slot, ingress, connection reuse and error. `deploys.jsonl` records the change and completion times, state, old and new container IDs, and both probe timestamps. `events-mN.jsonl` records the engine's stop signals and exits. `version.txt` gives the version and binary hash for each side. Use the AWS check's job record for the tested commit.

## Readiness and answers

The primary clock is `ready`, when the pod first flushed HTTP 200 to `GET /health?probe=ready` from the daemon's `nca-health` client. The daemon uses that same endpoint for both startup and readiness. `ready2` records the next such response, the readiness probe whose success triggers the daemon's ready report. Liveness uses `?probe=live`. See `daemon/src/state/deploy.rs` in `probes` and `daemon/src/machine/health.rs` in `http_probe` and `watch`. The primary clock starts the first-answer budget earlier. `result-readiness-probe.txt` rejudges the same raw data at `ready2` to show the effect of the second timestamp on any clause. The primary result remains `result.txt`. In the rehearsal, the two probes were 0.42 to 1.05 ms apart. Using `ready2` changed some measured values and left every clause verdict on both builds the same.

An answer is a 200 response measured when its body arrives. Combine the two ingress streams for the rubric's share and first-answer measurements and report each ingress's first answer as evidence. Count a timeout, connection error, closed connection without a complete answer, or non-200 status as a failure. Require all four streams to cover the deployment observation, with at least 49 starts per second on average and a longest gap of at most 0.5 s per stream. Use the end of their common interval for the last deployment of each app.

## The criteria

| # | Observed as | Counts as true |
| --- | --- | --- |
| 1 | The first answer of the new image, measured from the first new pod's primary timestamp | At most 1.0 s in all eight `roll` deploys. The median of the seven alternating deploys is at most 0.5 s. |
| 2 | The share of new answers in [first ready + 1 s, first ready + 2 s), and the answers from last ready + 4 s through the observation window | For all eight deploys, 3% to 25% of at least 50 answers in the first window. Every answer is new in the second window, with at least 50 answers observed. |
| 3 | Every full 1 s window within the measured one-ready-pod period of the slow deploy | The second pod is at least 4 s behind the first, both delayed pods are observed, and at least one answer comes from the new pod while it is the only one ready. The share is at most 45% in all windows with at least 50 answers. |
| 4 | Match each old container to the new container of the same app and slot. Compare the Docker die event to the replacement's primary timestamp. | All 24 are still running 9.5 s after their replacements are ready, and their eventual exits are observed. Report the Docker kill event separately, since the pod drains for 1 s after the stop signal. |
| 5 | All requests to the 3-pod app over the load observation, including while the volume app deploys | Zero failures. The period without a running volume pod is part of the separate recovery measurement in (6). |
| 6 | Time from the sole new pod's primary timestamp to its first answer. Record how long the old pod had been stopped and the request outage during replacement. | All three deploys at most 1.0 s, and every request started from ready + 1 s to the next deploy is answered by the new pod. |
| 7 | The deployment state returned by the SDK's `wait_ready` within 90 s | All 13 deploys end as `ready`, including the two initial deploys. |

A false criterion is `FAIL`. Missing evidence for a criterion is `NOT OBSERVED`. If a stream misses the rate or coverage requirement, the run cannot judge the criteria.
