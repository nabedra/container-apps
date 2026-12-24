# VROLL-001: what is observed and what counts

The row is in [rollouts.csv](../../rubrics/rollouts.csv). Run with `scripts/aws/check run VROLL-001` (`aws.sh`,
the timed machine). The product runs all seven sentences, then the control, the release build of 1.2.5
(`5deee38c`), runs the same and must fail (1) and (6). The exit code is 0 only when both hold.

## The set-up

| The row says | Here |
| --- | --- |
| 3 machines, 2 of them ingress | Containers with systemd on one AWS machine, all controllers. `m1` (`nca setup`) and `m2` (`join --ingress`) are the ingress |
| An app with 3 pods and a route | `roll`, `v.test`, plain HTTP, ready check `GET /health`. Its pod (`pod.py`) answers with its image and slot, and ends well on `SIGTERM` |
| Both images present | Pulled on all three machines before the first deploy, named by digest |
| 50 requests a second to each ingress machine | `load.py`: sent on a schedule, every second one over a kept connection, 5 s for an answer. The volume app gets the same load beside it |
| Seven deploys alternate | After the first deploy of image `a`: b, a, b, a, b, a, b, each after the old containers of the one before are gone and 15 s have passed since the last pod was ready |
| One more deploy, second and third pod 5 s later | An eighth deploy (`a`) whose pods of every slot but the lowest answer `/health` with 503 for 5 s after their start |
| A one-pod app with a local volume | `vol`, `vol.test`, one 64 MiB local volume. Three deploys (b, a, b) |

One clock: all containers, the load and the engines' events run on one kernel. All sentences are worked out from
`load.tsv` (every request: app, ingress, kept, start, end, status, version, slot, reason), `deploys.jsonl`
(when each change was ordered, its end state, the old and new containers, when each new pod's ready check first
passed) and `events-mN.jsonl` (when each container was told to stop and ended).

## The words

| Word | Read as |
| --- | --- |
| A pod is ready | The moment its ready check (`GET /health?probe=ready`) was first answered with 200, written down by the pod itself. Only NCA calls `/health` |
| An answer | A response with status 200, at the time it arrived, from both ingress machines together |
| A failed request | No answer within 5 s, a connection error, a connection closed without an answer, or a status that is not 200 |

## The sentences

| # | Sentence | Observed as | Counts as true |
| --- | --- | --- | --- |
| 1 | The first answer of the new version at most 1 s after its first pod is ready in every deploy, at most 0.5 s in the median | Arrival of the first answer of the new image, minus the first ready time | All eight deploys of `roll` at most 1.0 s; the median of the seven at most 0.5 s. Each ingress machine's own first answer is printed, not judged |
| 2 | From the first to the second second after that moment 3% to 25% of the answers; from 4 s after the last pod is ready all of them | Answers that arrived in [ready+1 s, ready+2 s); answers from last ready+4 s to the next deploy | All eight deploys: the share within 3% to 25% of at least 50 answers, and no old answer later on, of at least 50 |
| 3 | While one of 3 pods is ready, never more than 45% of the answers of any second | The slow deploy, between the first and the second pod's ready time: every span of 1 s that lies in it, starting at any answer, with at least 50 answers | Every span at most 45%; the second pod at least 4 s after the first; the new version gave at least one answer in that time, else no share was seen (`NOT OBSERVED`) |
| 4 | Every old container still runs 9.5 s after its replacement got ready | The `die` event of each old container against the ready time of the new container of the same app and slot | All 24 at least 9.5 s. When the stop was ordered, and that they stopped at all, is printed |
| 5 | No request fails in any deploy | All requests to `roll`, over the whole load, the volume app's deploys included | None failed. The volume app is not counted here: it has no pod between stop and start, which the row's (6) measures |
| 6 | The one-pod app with a local volume answers again at most 1 s after its new pod is ready | Arrival of the first answer of the new image minus the new pod's ready time | All three deploys at most 1.0 s, and every request started from ready+1 s to the next deploy is answered by the new pod |
| 7 | Every deploy ends as succeeded | The deployment's state after `wait_ready` (90 s), first deploys included | All `ready` |

A sentence that broke is `FAIL`. One that could not be seen (a deploy without new ready pods, a missing event) is
`NOT OBSERVED`. A load that did not keep 49 requests a second to a target, or paused more than 0.5 s, ends the run
without any sentence.
