# IDM-203 expectations (fixed before the first run)

Record: `crons.runs.trigger` creates exactly one run per call, and a retry with the same key returns the original run;
`crons.runs.cancel` is idempotent. Read on 1.2.2 (README.md reading table): `crons.runs.trigger` is `cluster.jobs.run(job_id)`
(`POST /v3/jobs/{id}/runs`), `crons.runs.cancel` is `cluster.jobs.runs.cancel(run_id)` (`POST /v3/runs/{id}:cancel`), `CronRun`
is `JobRun`, a cron that is triggered by hand is a manual `Job`. The idempotency rules are those of v2.md section 6.1, which
`docs/api/v3.md` line 9 keeps. No table row covers: "in-process 3-controller cluster, fake runtime" (the brief
`INPROCESS.md` moves it to the live cluster with its 3 controllers and Docker, and a "fake runtime start and stop counter"
becomes Docker's event stream of each machine), "one cancelled event" (read as the committed `run.cancelled` event of the run,
`GET /v3/events`), "20 seeds" and "`NCA_FULL=1`" (the script takes `--seeds 20`, which is what `NCA_FULL=1` selects here).

Setup per seed S (S = 1..20, `random.Random(S)` fixes every choice below and is written into `seeds.jsonl`):
3 controllers m1, m2, m4 (the leader is read from `cluster status` at the start). The seed shuffles the 3 controllers
(`ctl_order`); client i of 5 attaches to `ctl_order[i % 3]`; the seed draws which client makes which call and the order in
which the threads of a concurrent case are started. Every call of every client goes through a recording TLS proxy in front
of the controller the client is attached to (one proxy per controller; they log arrival and answer time of each request,
the idempotency key, the status, the run id of the answer). Reads that the check makes itself (state of a run, list of runs,
events) go direct to a controller.
Jobs of the seed: `sNN-drop` and `sNN-conc` (`requires` a label no machine has: their runs stay pending, no pod),
`sNN-long` (a command that sleeps and exits 143 on SIGTERM), `sNN-ok` (exit 0), `sNN-bad` (exit 3).

Case 1, dropped responses. 10 sequential `jobs.run("sNN-drop")` calls. For each key the proxy lets the request through to
the controller, reads the whole answer (the run is committed), and drops the first answer of that key, cut at a point the seed
draws (0 bytes, after the headers, in the middle of the body, FIN without TLS close_notify). The SDK retries inside the call
with the same key. Expected, per seed:
 1a. the 10 calls return 10 distinct run ids;
 1b. the job has exactly 10 runs, read through each of the 3 controllers, the same 10 ids in each;
 1c. for each of the 10 keys: the first answer was cut (10 of 10), at least 2 requests with that key reached the controller,
     every answer of that key (the cut one, as the proxy saw it complete, and the retry's) carries the same run id, and the id
     returned by the call is that id;
 1d. the daemon's answers for a key are 201 (recorded, not judged: whether the retry body equals the first byte for byte).
Case 2, concurrent triggers. 20 `jobs.run("sNN-conc")` calls from 5 clients (4 threads each, all released together by a
barrier, after each client made one read so that every connection is up), distinct keys. Expected:
 2a. 20 distinct run ids returned; 20 distinct keys at the proxies;
 2b. the job has exactly 20 runs through each of the 3 controllers, equal to the 20 returned ids;
 2c. the calls overlapped: the number of requests of this case in flight at the same time at the 3 proxies (arrival to
     answer) reaches at least 10 (recorded with the client-side start and end times).
Case 3, cancel on a running run. Two runs of `sNN-long` per seed, each started and seen `running` (with its machine) before
the first cancel. Run C: 3 sequential cancels (3 different clients), then 5 concurrent cancels (5 clients, barrier). Run B:
5 concurrent cancels at once on a fresh running run (the real race; run C's concurrent part meets a run already ended).
Expected for each of C and B, per seed:
 3a. every cancel call returns without an exception (8 of 8 for C, 5 of 5 for B);
 3b. the final state is `cancelled` through each of the 3 controllers, reached within 30 s of the first cancel;
 3c. no further change: the run as read the first time it was `cancelled` equals, as JSON, the run read 4 s after the last
     cancel (all fields, so state, exit code, finish time and attempts), and equal through the 3 controllers;
 3d. exactly one `run.cancelled` event of the run (all events `run.*` of the run: one `run.started`, one `run.cancelled`);
 3e. exactly one container stop of the run's container on the run's machine and on no other machine: Docker events of the
     container name `nca-_crons-<job>.<run>-1-g1` show `stop` 1, `die` 1, `kill` 1 (signal 15), `start` 1, and `kill` with
     another signal 0; `destroy` is recorded (at most 1). The count of `stop` events is the witness for "one container
     stop" (Docker emits it for a stop that acted, not for a stop of an already stopped container).
Case 4, cancel on finished runs. One run of `sNN-ok` and one of `sNN-bad`, each seen `succeeded` (exit code 0) and `failed`
(exit code 3). 2 cancels each (2 different clients). Expected:
 4a. all 4 calls return without an exception;
 4b. the run read through each of the 3 controllers after the cancels equals, as JSON, the run read before (state and exit
     code unchanged: `succeeded`/0 and `failed`/3);
 4c. the events of the run are exactly `run.started` and `run.succeeded` (or `run.failed`): no `run.cancelled`;
 4d. no `kill` or `stop` Docker event for the container of the run.
Case 5 (spec sentence, not in PASS): `jobs.runs.cancel("r-0000000000000000")` raises exactly `NotFoundError` (404 `not_found`).
Case 6 (extra): at the end of a seed the 30 pending runs of `drop` and `conc` are cancelled with raw `POST :cancel`; each is
`cancelled` afterwards with exactly 1 `run.cancelled` event (recorded as observation, not part of the record).

"Equal as JSON" (3c, 4b) means every field of `GET /v3/runs/{id}` except `usage`, which the machine fills in some time after
a run ended and which release 1.2.3 replaces.

Whole run: 20 of 20 seeds pass every expectation above. Not judged: timings, the number of attempts the SDK needed beyond 2.
Not tested (not in the record): `usage`, prices and costs (release 1.2.3 replaces them).

Negative control: the same check against a daemon built from `ignore-key.patch` (the one line of `idempotency_key` in
`daemon/src/api/http.rs` that reads the `Idempotency-Key` header reads a header nobody sends, so no write has a key). Expected:
case 1 fails in every seed in the way the record names: the retry creates a second run (`1b` sees 20 runs, not 10; `1c` sees the
retry's answer carry another run id than the cut answer). Cases 2 to 5 do not depend on the key and are expected to behave as
in the real run.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/IDM-203/run.sh` (about 15 minutes with the cluster), `CONTROL=1` for the control.
