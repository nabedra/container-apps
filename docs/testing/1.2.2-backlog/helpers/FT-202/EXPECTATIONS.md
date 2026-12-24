# FT-202 expectations, fixed before any run

## The pass criteria, numbered

1. "In-process cluster, fake runtime, the cluster's real clock (...waited for in real time); plus a live crash-loop run."
2. "A 3-pod app serving v1 behind a route, then v2 variants: (a) never passes ready, (b) exits with code 1 at once, (c) image pull fails, (d) becomes ready at 9 min 30 s, (e) becomes ready at 10 min 30 s."
3. "For (a), (b), (c), (e): the 3 old container IDs are unchanged and ready for the whole period,"
4. "the deployment is `failed` by 10 min 5 s (earlier for (b)),"
5. "`apps.history()` gains only the v2 revision (no automatic revision),"
6. "and a fixed redeploy completes within 120 s."
7. "For (d): the rollout completes and never reports `failed`."
8. "Live: crash-looping v2 on three Docker machines with 1 request per second through the route for 5 minutes: 0 failed requests."
9. "Negative control: a build that rolls back on failure adds a revision and fails."
10. "Live cluster, three stateless apps, each at 3 pods ready at v1 behind a route, updated to (a) a digest-pinned image whose pull fails, (b) an image that exits with code 1, (c) an image whose `ready` probe never passes:"
11. "over 12 minutes polled every 1 s, 3 v1 pods stay ready with unchanged container ids,"
12. "at most 1 new pod exists"
13. "and 1 request per second through the route is answered with v1's body 100 percent of the time;"
14. "the deployment reports `failed` by minute 11 and `wait_ready` raises `DeploymentFailedError`;"
15. "a working v2 then completes within 180 s with no failing pod left."
16. "Negative control: a build that removes an old pod when its replacement starts rather than when it is ready fails (c)."
17. "Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## Readings

| The record says | Read as | Source |
|---|---|---|
| In-process cluster, fake runtime | Live cluster of three Docker machines, all three controllers and voters; start and stop counts from each machine's Docker event stream | the reading used in this backlog for records that name an in-process cluster; no reading table covers it |
| `DeploymentFailedError` | `DeploymentError` with `state == "failed"` | reading table |
| `wait_ready` | `Deployment.wait_ready` of the deploy's receipt | SDK |
| image pull fails; a digest-pinned image whose pull fails | A reference `<registry>/live/ft202@sha256:D` whose manifest the registry does not have. The deploy accepts it and the pull fails on the machine | no table covers it |
| the deployment is `failed` | `GET /v3/deployments/{id}` of the v2 deploy answers `failed` | API v3 |

## Fixtures

Every app has `scale=3`, `reserved_cpu=0.02`, `max_cpu=0.5`, `reserved_memory=16Mi`, `max_memory=64Mi`, port 8080, health `/cgi-bin/health`, and one `https=False` route. The image is busybox `httpd`; `probe=live` always answers 200; `probe=ready` answers 503 until the container is `READY_AFTER` seconds old. `/` answers the image's body.

| App | v2 image | Part |
|---|---|---|
| `p-a` | ready never | criteria 2 to 6, variant (a) |
| `p-b` | `sh -c "exit 1"` | variant (b) |
| `p-c` | missing digest | variant (c) |
| `p-d` | ready after 570 s (every new pod) | variant (d), criterion 7 |
| `p-e` | ready after 630 s (every new pod) | variant (e) |
| `l-a`, `l-b`, `l-c` | missing digest, exit 1, ready never | criteria 10 to 15 |
| `crash` | `sleep 3; exit 1` | criterion 8 |
| `room` | working image with `reserved_cpu=1.9` (no machine has room) | the specification's sentence on a pending surge pod; outside the pass criteria |

All apps run at the same time on one cluster, each a separate app with its own route, so every sentence is read per app. "v2 becomes ready at 9 min 30 s" is taken for every new pod of v2 (not only the first), so (d) rolls one pod at a time for about 29 minutes and each new pod has its own 10 minutes.

## Definitions and bounds

- Time zero of an app is the moment its v2 deploy call is sent. The 10 minutes of criterion 4 are counted from the start of the new pods, as the specification says ("within 10 minutes of starting"): from the placement time `apps.pods` reports for the first new pod (`created_at`). The time from the send is reported beside it. Criterion 14 ("by minute 11" of the observation) and the other bounds are counted from the send.
- Period: from time zero to the send of the fixed redeploy, at least 720 s for every app.
- Criterion 3 and 11: in every 1 s poll of `apps.pods` the pods of the v1 generation are the same 3 ids, all `ready`; in every 1 s `docker ps` of every machine the 3 v1 container ids of the baseline are running; no `die`, `kill`, `stop` or `destroy` event names one of them.
- Criterion 4: the first poll that reads `failed` is at most 605 s after the placement of the first new pod for `p-a`, `p-b`, `p-c`, `p-e`, and for `p-b` earlier than 605 s by its crash loop (reported). Criterion 14: at most 660 s for `l-a`, `l-b`, `l-c`, and `wait_ready` raises `DeploymentError` with state `failed`.
- Criterion 5: at the end of the period `apps.history()` holds exactly one entry more than before v2, and its image is the v2 image of that app. The app's declaration still names that image.
- Criterion 6: the first poll of the fixed redeploy's deployment that reads `ready` is at most 120 s after its send. Criterion 15: at most 180 s, then 3 pods, all of the new generation and ready, none failed, and no running container of an earlier generation.
- Criterion 7: no poll and no `wait_ready` of `p-d` reads `failed`; `wait_ready` returns `ready`; 3 ready pods of the v2 generation at the end.
- Criterion 8: requests to `crash` sent from time zero to time zero + 300 s, one each second, alternating between the two ingress machines, 10 s client timeout. Failed means anything but 200 with v1's body. 0 failed of about 300.
- Criterion 12: never more than 1 pod of a newer generation in `apps.pods`, and never more than 1 running container of a newer generation on all machines together. Containers in other states are counted and reported.
- Criterion 13: every request sent to `l-*` in the period answers 200 with v1's body.
- An API call answered `503` that names no leader is sent again for up to 30 s; every such retry is counted and reported. A route request is never retried.
- The counted part starts when the 1-minute load is below 8, after waiting up to 30 minutes.

## Negative controls

- Criterion 9: patch `rollback-on-failure.patch` (the apply of a new `failed` rollout state also rolls the app back to its previous revision). Run on `p-b` alone for 120 s. Expected: criterion 5 fails (an extra revision).
- Criterion 16: patch `retire-on-start.patch` (a ready old pod is retired when its replacement's container runs, not when it is ready, in the reconciler and in the apply step that re-checks the release). Run on `l-c` alone for 120 s. Expected: criterion 11 fails (a v1 container stops).
