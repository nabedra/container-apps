# COR-212 expectations, fixed before any run

## The pass criteria, numbered

1. "In-process cluster with fake probe responders and a live run with a small HTTP server image whose `/h` handler answers per the `probe` query and can be toggled. 3 pods behind a route with 20 requests per second."
2. "(1) In the live run the image's server log shows the exact request targets `/h?probe=ready` and `/h?probe=live` from the daemon."
3. "(2) Toggle one pod to ready 503 / live 200: it receives 0 requests after 20 s (...), is absent from `api.internal` answers, `ready_pods == 2`, its container ID is unchanged over 5 minutes of real time; toggled back, it receives traffic again within 30 s."
4. "(3) A pod answering `/h` with 3xx counts healthy."
5. "(4) A pod that never answers ready gets 0 requests."
6. "(5) An app without `health` whose port is closed is not ready; opening the port makes it ready."
7. "Negative control: a build that sends the same probe without the query string cannot make the pod ready-only unhealthy and fails (2)."
8. "(6) Live, `health="/health"` on 3 pods polled every 200 ms: no pod is ready before its first passing probe; `?probe=ready` held at 503 for 9 s on pod 1 (at most 2 failed ready probes at the 5 s cadence): it stays ready; held for good: within 45 s it reports `ready` false and `running` with its container id and process start time unchanged; cleared: ready within 20 s. An app without `health` whose process opens its port 8 s after start is ready within 20 s of the open. Negative control: a build that restarts the container on a `ready` failure fails."
9. "(7) Live, a test image whose status per probe query, listening state and response delay are set through a control endpoint: readiness after 3 consecutive probes: 200, 302 and 399 pass; 400, 404, 500, a refused connection and a reply 1 s later than the timeout fail; without `health` a TCP connect to an open port passes and to a closed port fails; each case runs 3 times and all agree. Negative control: a build that counts 4xx as success fails."
10. "Evidence: commit hash, test names, seeds, the command and the run log kept under the record's evidence folder."

## Readings and mapping

| The record says | Read as | Source |
|---|---|---|
| `PodSpec.health` | `App.health` | reading table |
| `AppStatus.ready_pods` | `cluster.apps.status(id).ready_pods` | SDK; names unchanged |
| `api.internal` answers | A answers for `api.internal`, asked every 200 ms from the resolver of a pod of an app that declares `connects_to=["api"]` | settled reading of COR-074 (`connects_to`) |
| In-process cluster with fake probe responders | The live cluster: four Docker machines, controllers m1, m2, m4 (m1, m2 ingress), worker m3 | decided for this backlog; no reading table covers it |
| container ID | The Docker ID of the pod's container on its machine. The daemon restarts a pod in place, which keeps the ID, so `State.StartedAt` and the server's process start time are compared too | no table covers it |
| pod 1 | The pod of slot 1 | no table covers it |
| first passing probe | The first `probe=ready` request the server answered with 200, by the server's log. All containers share the host's clock | no table covers it |
| held at 503 for 9 s | Set about 0.7 s before a ready probe is due, cleared 9 s later, so that it covers two probes: the most the record allows | no table covers it |
| each case runs 3 times | Three pods of one app each run the case once, side by side | no table covers it |
| readiness after 3 consecutive probes | Each case is read on each pod from a pod that is not ready (`a`) and from a ready pod (`b`), 2 s after the server has logged 3 ready probes under the case (held reply: 4 s, as the third probe first runs out its 2 s timeout; refused port and TCP cases, which log no ready probe: 17 s after the change, which is 3 intervals of 5 s plus 2 s). A pass case must read ready in both, a fail case not ready in both | the specification: "after 3 consecutive failures ... `ready` false; one success makes it ready again" |
| from a pod that is not ready, TCP closed port | A TCP pod is only made not ready by closing its port, so the closed port case has direction `b` only; the pod that was never ready with a closed port is (5) | no table covers it |
| a reply 1 s later than the timeout | The ready answer is held 3 s (the timeout is 2 s), then sent with status 200 | no table covers it |
| refused connection | Port 8080 closed, the control port 9000 stays open. The refused probes are counted by the pod's `Tcp: OutRsts` | no table covers it |

## Fixtures

Image `helpers/COR-212/image` (python:3.11-alpine, `server.py`). Every app: `port=8080` unless said, `reserved_cpu=0.05`, `reserved_memory="32Mi"`, `max_memory="128Mi"`.

| App | Declaration | Part |
|---|---|---|
| `api` | 3 pods, `health="/h"`, route `api.cor212.test` (`https=False`) | (1), (2), (3) |
| `q` | 1 pod, no port, `connects_to=["api"]`, runs `qry.py` | DNS of (2) |
| `never` | 3 pods, `health="/h"`, route `never.cor212.test`, `READY=503`; slots 0 and 1 are set to 200, slot 2 never | (4) |
| `shut` | 1 pod, no health, `CLOSED=1` | (5) |
| `six` | 3 pods, `health="/health"`, `READY_AFTER=10` | (6) |
| `late` | 1 pod, no health, `OPEN_AFTER=8` | (6) |
| `seven` | 3 pods, `health="/h"` | (7), HTTP cases |
| `seventcp` | 3 pods, no health | (7), TCP cases |

Load: 20 requests per second to each of the two routes, alternating between the ingress machines, 10 s client timeout.

## Bounds

Pod state is the admin API's, polled every 200 ms (`ready_pods` every 1 s). Times are from the moment the control call was sent; in (7), 'the change' is when the server applied it (its own clock, which is the host's), and the probes counted are those after it.

- (1): the logs of the pods of `api`, `six`, `never` and `seven` hold requests from user agent `nca-health` with targets exactly `/h?probe=ready` and `/h?probe=live` (`/health?...` for `six`), and no other health target.
- (2): 0 requests at the toggled pod later than 20 s after the toggle, up to the toggle back; no `api.internal` answer received in that window holds its address; every `ready_pods` in that window is 2; the container ID, `StartedAt` and process start are the same in every sample (each 5 s) for at least 300 s; the first request at the pod after the toggle back comes within 30 s.
- (3): a `api` pod that is not ready is set to 302 for both probes: it becomes ready, receives requests, stays ready for 60 s while it answers 302 to ready and at least 4 live probes, with the same container and `StartedAt`, and the daemon follows no redirect.
- (4): the third `never` pod logs 0 `REQ` lines from its start to the end of the run (at least 360 s, beyond the 5 minute start-up check), while the other two receive requests.
- (5): no poll reads `shut` ready during at least 40 s with the port closed; after the port is opened a poll reads it ready (no bound in the record; reported).
- (6): for each `six` pod, the first poll that reads it ready is later than its first 200 answer to `probe=ready`. Under the 9 s hold at most 2 ready probes fail and every poll reads the pod ready. Under the lasting hold a poll reads `ready` false within 45 s, with state `running`, and container ID, `StartedAt` and process start unchanged up to the clear (60 s after the set). After the clear it is read ready within 20 s. `late` is read ready within 20 s of its `OPEN` line.
- (7): the table above; all three pods agree for every case.
- (2)'s control: part (2) with a hold of 60 s in place of 300 s, against a build that sends both probes without the query. Expected to fail on the requests, the DNS answers and `ready_pods`.
- (6)'s control: part (6) against a build that restarts the container when a ready pod fails its ready check 3 times. Expected to fail on the unchanged process.
- (7)'s control: part (7) against a build that accepts 200 to 499. Expected to fail on 400 and 404.

An API error on a poll is recorded and the next poll goes on; the number is reported. The counted run starts under the shared lock once the 1-minute load is below 8, after waiting up to 30 minutes.

## Where COR-056 touches this

Until a pod passes its first ready check, or 5 minutes have gone by, the daemon asks `probe=ready` every 2 s and restarts nothing (the start-up check, COR-056). Nothing here judges a restart inside that time. (4) is watched past the 5 minutes, and its pod answers `probe=live` 200. (5) judges readiness only. The 5 s and 10 s cadences of the specification are measured after the first pass.

## Second attempt, fixed before its counted run

Only point (7) is run, once and whole (`run.sh OUT_DIR rerun7`): every status, the listening states and the held reply, from not ready and from ready, on a fresh cluster of four machines. No expectation, bound or judged instant above changes. Binary `nca-dffcb3e0`, the same as before.

What differs from the first counted run:

- (7) runs alone. The first run had parts 2 to 6 in the same cluster at the same time, with 40 route requests per second.
- `/var/lib/nca` of each machine is a tmpfs of 1 GiB, mounted before `nca install`, because the host's disk is short and (7) asks for no state that survives a machine. The first run kept it on disk.
- The counted run waits, under the shared lock, up to 60 minutes (not 30) for a 1-minute load below 8.
- Recording only: `votes.py` reads each controller's Raft vote (term, leader node) from its `raft.db` every 0.5 s, read only; each pod poll records how long its answer took, the votes and the load; each case records the same beside its reading, and when the third probe came; the election lines of the controllers' journals are kept. `analyze.py` prints these as `info` lines; its checks are unchanged.
- An API answer that is an error is recorded and the next poll goes on, as before; `analyze.py` counts them.

One uncounted shake-out went before it: `run.sh OUT_DIR shake7`, the 200 case alone on a cluster of its own, which was then removed.
