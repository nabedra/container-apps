# RES-303 expectations, fixed before the counted run

Product: `nca 1.2.3`, the release binary built from `be1fcf99` (sha256 starts `9edad2e8`). Everything below is written before the first run of
`check.py`. It is not changed after a result. The harness is shaken out once before the counted run (uncounted); that may change harness mechanics
only, and each such change is listed in the note.

## Reading of the names, and what no table row covers

| The record says | Read as | Source |
|---|---|---|
| a handler, an app's handlers, a handler pod | a `Job(on=[...])`, those jobs, an attempt of its run | ledger table; COR-317 and COR-318 rows of "Readings settled later" |
| handler `pod_spec` cpu 0.5, memory 256Mi | `reserved_cpu=0.5`, `reserved_memory="256Mi"` | ledger table |
| removing the app | `jobs.remove` of the handler jobs | COR-318 row (a handler is a job outside the app) |
| `machines.resources` | the `resources` member of each `Machine` of `machines.list()` | COR-304 row |
| in-process cluster, fake registry | the live cluster; the fixture's `registry:2` with its access log, and `docker events` of each machine | no table row; a live cluster is the stronger setting |

Not covered by a table row. Both texts are written; the check measures both where both can be run.

1. **Which handlers run on controllers.** The record: every handler. 1.2 (`plans/1.2.0/jobs.md`): "Ordinary `Job(on=[...])` runs on normal workload
   capacity"; only `infrastructure=True` jobs are controller-only, and they accept only `capacity.needed`, `machine.idle` and the volume operations.
   So the record's handler is an infrastructure job.
2. **How much is reserved.** The record: "The largest cpu and memory among an app's handlers". 1.2 (`jobs.md`): "Charge the sum of concurrent family
   reservations on **every controller**". Two arrangements are run. A: the 0.5 / 256Mi handler is an infrastructure job and the app's other handler
   (0.1 / 128Mi) is an ordinary event job. B: both are infrastructure jobs (`capacity.needed` and `machine.idle`).
3. **The event.** An infrastructure job cannot be started by an app's event, and 1.2 refuses a `capacity.needed` responder without a `MachineScale`.
   The event is `capacity.needed`, fired by raising `MachineScale` from `min=0, max=1` to `min=2, max=2` (one raw `POST /v3/deploy`), closed again after.
4. **The error of a refusal.** The record: "rejected at deploy (ValidationError)". Judged: refused at deploy with nothing committed (R). Whether the SDK
   exception is `ValidationError` is measured apart (L).
5. **Pre-pull.** The record: "Handler images are pulled onto every controller when the app is deployed". 1.2: "Pre-pull pinned images on every
   controller" under "Infrastructure responders". The ordinary handler's image is counted and reported (L).

## The cluster

Five machines of the live fixture: controllers m1 m2 m4 (m2 ingress), worker m3, and m5 idle until the joiner step. Each 2 CPUs and 3 GiB.
All on the laptop: the record has time bounds and needs a fifth machine, so it does not go to a GitHub runner.

## Expectations

R is required (sets the exit code). L is the record's wording where 1.2 words it otherwise; it is reported and does not set the exit code.

- S0 (R) 3 controllers and 1 worker active, 3 voters; every machine runs the named binary.
- F1 (R) fixture: a filler on m2 alone leaves m2 exactly 0.3 CPU available. A deploy of the handler asking 0.301 CPU is refused, and afterwards the
  revision, the jobs, the apps, the machine scale and every machine's resources are as before, no new event names the job, and no machine pulled its
  image (no blob fetched, no `pull` event; the leader's engine asks for the manifest to pin the digest, which is not a pull). The same deploy asking 0.3 is accepted. L: the exception is `ValidationError`.
- B1 (R) arrangement B, before any event: on each controller `allocatable` and `available` are lower than before by exactly 600 millicores and 384 MiB
  (the 1.2 sum), `allocated` unchanged, the worker's numbers unchanged. L: lower by exactly 500 millicores and 256 MiB (the record's largest).
- B2 (R) each controller asked the registry once for each of the two images, the worker never. B3 (R) after the two jobs are removed every number is back.
- A1 (R) arrangement A, before any event (no run of either job): on each controller `allocatable` and `available` are lower by exactly 500 millicores
  and 268435456 bytes, `allocated` unchanged; the worker unchanged.
- A2 (R) the handler's image: each of m1, m2, m4 fetched its image (config blob and layer) exactly once, m3 never, and over every later run no machine
  but the joiner asked the registry for it or logged a `pull` of it. L: the other (ordinary) handler's image is on every controller after the deploy.
- C1 (R) after the fill every one of the four machines has 0 CPU and 0 bytes of memory available, and 4 further pods of 0.001 CPU stay `pending`.
- C2 (R) after the fire, a run of the handler ends `succeeded` with exit code 0 on a controller, and its container's `die` event is at most 10 s after
  the deploy request was sent.
- C3 (R) the controller of that run is killed (`docker kill`), whether it leads or not, and the event is fired at once. A run of that fire starts (Docker
  `start` event) on another controller at most 10 s after the first send of the request, and ends `succeeded` with exit code 0. A `503` that names no
  leader is sent again for up to 30 s, counted; the 10 s are counted from the first send.
- C4 (R) on the full cluster, an update of the handler to 0.501 CPU is refused with nothing committed.
- C5 (R) m5 joins as a controller while the killed one stays down. From the start of its `nca join`, within 60 s m5 has fetched the handler image from
  the registry and holds it. Its `responder_reserved` is 500 millicores and 256 MiB and its `allocatable` is lower than m4's before-numbers by the same.
- C6 (R) the fillers and the further pods are removed, then both jobs. Every live controller's and the worker's `allocatable` equal the numbers before,
  `responder_reserved` is 0 on m5 too.
- X1 (R) no `machine.idle` event names a controller and `idle_since` of every controller is null at every read.

Every timed step (C2, C3, C5) first waits for a 1-minute load below 8, up to 30 minutes, and records `uptime`.

## Negative control (mutant `mut-RES-303`)

`handler-as-ordinary.patch`: in `place_run` (`daemon/src/jobs/mod.rs`) a handler run is placed by the ordinary placement, as any other run, not by the
handler rule. The same `check.py` with `--through fire1` on the mutant must fail C2: the run fired on the full cluster stays pending for 60 s and no
container of it starts. A1 and C1 are expected to hold on the mutant (the reservation is unchanged). To show that the mutant runs otherwise, the check
then removes one controller's filler and expects the same run to start; that line is reported, not judged.

## Round of 2026-12-23: what is added, fixed before the counted runs

The expectations above stand. The product is `backlog/1.2.2` at `c882b22e` (the runner builds it from the branch; `daemon/` is unchanged by this check).
The runs are made on GitHub runners, five (or four) machines of 2 CPUs and 3 GiB on a runner of 4 CPUs. These are added or changed, each with its
reason:

1. **The kill step has one form**, the one that failed: the killed controller leads the cluster and has run the first run. Placement picks the
   lowest-numbered controller when all are free, so the check makes that controller (m1) the leader before each first run, by stopping the daemon of
   whichever other controller leads until another leads, and starting it again (counted and reported; the first shake-out restarted it, and a
   restarted leader came back as the leader), and requires both facts (C3a, K).
2. **The request's two times.** The earlier note measured a request sent 0.47 s and one sent about 11 s after the kill. Both are run: at once (0 to
   0.5 s after the kill command) and 10 s after it. The 10 s bound stays counted from the first send of the request.
3. **Rounds** (`--through rounds --rounds 5 --send-after 0` and `10`): one cluster each, four machines, arrangement A on a full cluster. Each round:
   m1 leads, a fire whose first run starts on m1, the scale closed, m1 killed, the request, the run judged (K<n>: starts on another controller within
   10 s of the send, exits 0). Between rounds the killed controller is started again after the cluster has committed it unreachable; the further pods
   are removed for its return and deployed again, so that its filler gets the room back. The request goes through the two surviving controllers in
   turn. A round is run even after a round that failed.
4. **A2 in the rounds** judges blob fetches and `pull` events after the fill; manifest requests of restarted daemons are reported, not judged.
5. **The whole record** (`--through all`, five machines) runs once with the request at once; its kill step is one more round.
6. **For the note** (`--through long`, not a sentence of the record; L only; run in the shake-out dispatch and not repeated): the handler's run sleeps 150 s; its controller (m1, leading) is killed
   10 s into it; the scale stays raised; the next attempt's start, every running container of the run every 0.5 s on every controller, and what the
   returned controller does with the old container are reported.
7. After the cluster is enrolled, a `wg could not configure` line in m1's journal aborts the run (exit 97): a runner that cannot carry the cluster.
