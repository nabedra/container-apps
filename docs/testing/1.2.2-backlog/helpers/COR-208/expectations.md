# COR-208 expectations (fixed before the first run)

Record text (binding): a deploy that changes only `labels`, only `handlers`, only `routes`, or a connection deployed or
removed through `connections` does not restart the app's pods: container IDs, the app's generation and the number of
ready pods stay unchanged and no surge pod is started. A labels change is committed as a revision with
`Change.requires_rollout == False` and shows in `apps.get`. A route change reconfigures ingress: a new route serves, a
removed route stops serving, and the app's other routes keep answering without a failed request. A connection change
alters which flows are admitted and nothing else.

Pass criteria: in-process cluster with fake runtime and a live run on three Docker machines. A 3-pod app with 2 routes,
ready. Apply in turn: a labels change, a handler added then changed, a route added on a new path, a route's path
changed, a route removed, a connection deployed and removed. After each step: the 3 container IDs are unchanged,
`AppStatus.generation` is unchanged, the runtime start counter for the app's pods is unchanged and ready pods stay at 3
for the whole step (sampled every 100 ms). Live: 20 requests per second to the route that stays throughout all steps: 0
failed requests; the added route answers within 10 s and the removed route stops answering within 10 s of its commit.
Positive control: an image change in the same sequence replaces all 3 pods. Negative control: a build that treats labels
as a rollout field fails the first step.

## Reading on 1.2.3 (written before the run)

| The record says | Read as | Covered by a table? |
|---|---|---|
| in-process cluster with fake runtime and start counter | the live cluster of the fixture (3 controllers, 1 worker); "start counter" is the number of `start` events of Docker on all 4 machines for containers whose `nca.alloc` label names the app | INPROCESS.md of this run, not the README table |
| "three Docker machines" | the 4 machines of `live prepare && live enroll` (m1, m2, m4 controllers, m3 worker; m1, m2 ingress); the 3 pods are placed by the scheduler anywhere | no table; the fixture is fixed |
| `handlers` of an app | a `Job` with `on=[...]` ("Handler(event, ...) in an app" is `Job(on=[...])`); "a deploy that changes only handlers" is a deploy of the unchanged app together with the added or changed job; the app's own declaration is submitted identical. What the handler's pods do is COR-318's | README table, last row group; the batch form is my choice and is written here |
| `connections` deploy and remove | `connects_to` on the source app: added then removed on `web` (target `peer`) | README table |
| "the runtime start counter for the app's pods" | Docker `start` events (action exactly `start`) of containers labelled with the app, summed over the 4 machines, from before the first deploy | not in a table |
| "ready pods stay at 3 for the whole step (sampled every 100 ms)" | `GET /v3/apps/web/status` `ready_pods` every 100 ms from 0.5 s before the deploy call to the end of the step's settle time | no table |
| `AppStatus.generation`, `Change.requires_rollout` | same names in the 1.2.3 SDK (`apps.status().generation`, `Deployment.changes[i].requires_rollout`) | no change |
| "seeds" in the evidence list | the sequence is fixed, no random choice is made: no seed | not applicable |
| "the route that stays throughout all steps" | route `web208.test/stay` of `web` | |

Part of the record the tables do not cover: that the fixture has 4 machines where the record says three; that the in-process
cluster and its fake runtime are replaced by the live cluster (INPROCESS.md); the batch form of a handler step; that a
connection's source is the app (`web`) and the flow is observed from its pods towards a second app `peer`.

## Setup

`peer`: one pod, same backend image, port 8080, no route. `web`: 3 pods, backend `backend.py` (answers 200 for every path
with its app, pod, request target), image `live/py:3.11`, port 8080, health `/__nca_health`, labels `{"tier": "a"}`, routes
`web208.test/stay` and `web208.test/b`, both `https=False`. The ingress machines are m1 and m2; requests alternate between
them.

## The steps (in order) and what is judged after each

1. labels `{"tier": "a"}` -> `{"tier": "b", "team": "x"}`
2. handler added: Job `h208` (`on=["machine.left"]`, command `["true"]`), batch of `web` unchanged and the job
3. handler changed: the same job with another command and an env value
4. route added: `web208.test/c`
5. route path changed: `web208.test/b` -> `web208.test/d`
6. route removed: `web208.test/c`
7. connection deployed: `connects_to=["peer"]` on `web`
8. connection removed
9. positive control: image `live/py:3.11` -> `live/py:3.11b` (the same image with one more layer)

Every step is one `cluster.deploy` call. Its window is from 0.5 s before the call to 15 s after it returns (route steps
keep their probes until 12 s after it returns; the connection steps wait until the flow changes, at most 45 s).

For each of steps 1 to 8, required:
- (a) the set of the app's container IDs (all 64 hex, `docker ps -a` of the 4 inner Docker daemons, label `nca.alloc` of
  `web`) equals the set before step 1 (3 IDs), every one running, restart count unchanged;
- (b) `AppStatus.generation` and the `generation` of each of the 3 pods equal the value before step 1;
- (c) 0 Docker `start` events for containers of `web` in the window, and 3 in total since before the first deploy;
- (d) every status sample in the window (100 ms cadence) has `ready_pods == 3` and no sample failed; the largest gap between
  samples is reported and must be under 1 s (above it is a harness fault, reported);
- (e) no `Change` of the receipt has `requires_rollout` true; the cluster revision rises by exactly 1 (0 for none).
  Observed, not required: the `Change` list of each step.
- Step 1 also: a `Change` of kind `app`, id `web`, with a `labels` entry in its diff and `requires_rollout == False`;
  `apps.get("web").labels` equals the new labels; `apps.list(labels={"team": "x"})` has `web`; `apps.history("web")` has one
  more entry whose spec carries the new labels.
- Steps 2 and 3: `jobs.get("h208")` exists after 2 and shows the new command and env after 3; no `Change` for `web`.
- Step 4: on both ingress machines a request for `/c` is answered by `web` within 10 s of the start of the deploy call
  (measured to the end of the first answer; the commit is inside the call, so this is stricter than "of its commit"),
  and every later request is answered.
- Step 5: the same for `/d`; `/b` stops being answered by `web` within 10 s (the first request after the last answer that is
  not answered by `web`, measured from the start of the deploy call), and the requests after it stay unanswered.
- Step 6: `/c` stops answering within 10 s as for `/b` in step 5.
- Steps 7 and 8, observed and reported (the record sets no bound): from each of the 3 `web` pods, a TCP connection to the
  `peer` pod's address on 8080 and the name `peer.internal`, every 0.5 s. Before step 7 all 3 pods are refused and the name
  does not resolve; after step 7 all 3 connect; after step 8 all 3 are refused again.

Live traffic, required:
- 20 requests per second to `web208.test/stay` (alternating m1 and m2) from before step 1 to the end of step 8: 0 failed
  requests (a failed request is anything but status 200 with an answer of `web` for that path, or an error or timeout of 5 s);
  the number sent is at least 19 per second of the stream's duration (else harness fault).
- "The app's other routes keep answering": a stream of 10 requests per second to each route that exists and is not the one
  being changed: `/b` from the start until the call of step 5, `/c` from the end of step 4 until the call of step 6, `/d` from
  the end of step 5 until the end of step 8. 0 failed requests in those windows.

Positive control (step 9), required to hold for the check to be able to fail: the 3 old container IDs are gone, 3 new IDs
are running, the generation is above the earlier one, the start events of `web` rise by at least 3 within the step, and
ready pods are 3 again at its end. The same checks (a), (b) and (c) as for steps 1 to 8 are evaluated on it and must come out
false. The failures of the live traffic during step 9 are reported, not judged.

## Negative control

`labels-as-rollout.patch` (daemon): the pod's container environment gains the app's `labels`, so a labels change alters the
container view and starts a new generation: step 1 must fail (a), (b), (c) and `requires_rollout == False`. Same check,
same sequence, mutant binary `mut-COR-208` on a fresh cluster of the same prefix. The mutant run is the whole sequence.

## Where the counted run goes

The laptop. Reasons (RUNNER.md): the record judges two bounds of 10 s on ingress changes (first point), and the run builds
a derived image from `python:3.11-slim-bookworm`, which `live prepare` does not load (fourth point).
