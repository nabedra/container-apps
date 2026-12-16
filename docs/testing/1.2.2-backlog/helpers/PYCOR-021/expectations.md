# PYCOR-021: expectations, fixed before the first run

Record: "Cron and run calls return run snapshots" (python SDK, admin API v3). The check is `check.py`; this file is committed
before the first run and is not edited after it. Scripted part: `helpers/shared/endpoint.py`. Live part: the Docker fixture of
`~/nca123/bin/live` (3 controllers m1, m2, m4 and one worker m3) on the release binary `nca-99c364ed`, prefix
`nca-bl-pycor021`, subnet `172.31.247`. The SDK is `sdk/python/src` of this clone, and the negative control is a copy of it.

## Names: the record's words and today's

The README table gives `Cron(...)`, `cluster.crons`, `nca cron` -> `Job(schedule=...)` or a manual `Job`, `cluster.jobs`, `nca job`;
and `CronRun`, `crons.runs` -> `JobRun`, `jobs.runs`; `crons.deploy` -> `cluster.deploy(...)`; `/v2` -> `/v3`. It has no row for
the following, so they are mapped here from `docs/api/v3.md` (route tables and the CLI table), `plans/1.2.0/jobs.md` and
`sdk/python/src/nabedra_container_apps/_jobs.py`, before the run:

| The record says | Today |
|---|---|
| `crons.runs.trigger(cron_id)` | `jobs.run(job_id)`: `POST /v3/jobs/{id}/runs`, `201`, a non-repeatable write (`nca job trigger ID`). It is not under `jobs.runs`. Returns a `JobRun` |
| `CronRun` | `JobRun` (frozen dataclass, `==` compares every field) |
| `cron_id` (a field of `CronRun`, a parameter of `runs.list`) | `JobRun.job_id`, the wire field `job_id` (the daemon removes `cron_id` from the answer); `jobs.runs.list(job_id=None, *, state=None, limit=None)`, `GET /v3/runs?job_id=&state=&limit=` |
| `crons.runs.get(run_id)` | `jobs.runs.get(run_id)`, `GET /v3/runs/{id}` |
| `crons.runs.cancel(run_id)` | `jobs.runs.cancel(run_id)`, `POST /v3/runs/{id}:cancel`; the wire answers the run, the SDK returns `None` |
| `crons.pause`, `crons.resume` | `jobs.pause(job_id)`, `jobs.resume(job_id)`, `POST /v3/jobs/{id}:pause` and `:resume`; return `None` |
| `crons.runs.wait(run_id, timeout)` | `jobs.runs.wait(run_id, *, timeout="5m")`: polls `GET /v3/runs/{id}` every second. Terminal: `succeeded`, `failed`, `cancelled` and, new in 1.2, `skipped` |
| a cron with `schedule=None` | `Job(id, image=..., command=...)` with `schedule` and `on` omitted: the manual mode (jobs.md "Mode" table) |
| the states of a run | The SDK `RunState` and the daemon's `GET /v3/runs?state=` accept 7: `pending running succeeded failed cancelled skipped unknown` (the five of v2.md plus `skipped`, an occurrence skipped by `overlap="skip"`, and `unknown`, an attempt on a machine committed unreachable). "Each state the contract has" is these 7 |
| `runs.list`: "`running` lists the active runs" | The daemon filters `state = ?` exactly: `state="running"` lists the runs in state `running` and no `pending` run (daemon `state/read.rs` `cron_runs`) |

How a cancelled run ends, from `daemon/src/state/decl_cron.rs` `sync_run`, `api/v2/runs.rs` `action` and v2.md 11.10, as the
daemon source of this commit says: `cancel` answers `200` with the run; a run already terminal is answered unchanged
(idempotent). The run ends with `state` `cancelled`, `finished_at` set, `exit_code` null, `message` and `reason` "the run was
cancelled" (the probe of this note's author on the cluster showed the same), the event `run.cancelled`, and the attempt's
container is stopped and removed (`attempt` stays the latest attempt, no retry is placed for a cancelled run).
What `jobs.run` returns today: a `JobRun` read from the `201` answer, which the daemon builds "as created": `state` `pending`,
`attempt` 1, `started_at`, `finished_at`, `exit_code` and `message` null, `trigger` `manual`, `id` the new run id, `job_id` the
job's id. It is not the state the run has a moment later.

Terms. "The raw answer" is what the daemon sent: (a) the body the recording proxy captured for the very request the SDK made
(the SDK object must equal it field by field), and (b) a request of my own with `http.client` and the admin key straight to
the daemon, which does not use the SDK. "Equal to the raw answer" (`matches`): for `id`, `job_id`, `trigger`, `job_incarnation`,
`image`, `event_id`, `reason`, `revision`, `attempt`, `state`, `exit_code`, `message` the value is the raw value; for
`created_at`, `started_at`, `finished_at`, `scheduled_at` the SDK datetime is the raw millisecond integer (null stays `None`);
`attempts` has the raw entries; `usage` is `None` if and only if the raw value is null, else its `pod_ms` and `complete`
equal. No field is left out. Terminal states are `succeeded failed cancelled skipped`.

## Scripted expectations (S): one endpoint, `Job` id `nightly`, run id `r-42`

Run bodies are shaped as the daemon sends them (`api/v2/runs.rs` `with_usage`). The request log excludes `GET /v3/info`, the
handshake, which is counted on its own.

**S1** `jobs.run("nightly")` against `POST /v3/jobs/nightly/runs` -> `201` with run `r-42` of job `nightly`, state `pending`:
the result is a `JobRun` with `id == "r-42"`, `job_id == "nightly"`, `id != job_id`, equal to the body; the request log holds
exactly one request, a `POST`, body `{}`, with an `Idempotency-Key`.

**S2** `jobs.runs.wait(run.id)` with `run` from S1 and `GET /v3/runs/r-42` answering `pending`, `running`, `running`, then
`failed` with `exit_code` 3 and message "exit 3": returns without raising a `JobRun` in state `failed`, `exit_code == 3`, equal
to the last body; the log has exactly 4 requests, all `GET /v3/runs/r-42` (no query), and no request to any other route; the
gaps between consecutive requests are each at least 0.9 s and the 4 requests span at most 8 s.

**S3** `jobs.runs.get("r-42")` called 5 times with the answers `pending`, `running`, `running`, `succeeded` (exit 0), `succeeded`:
5 requests `GET /v3/runs/r-42` reach the endpoint (one per call, nothing cached or shared), and the 5 results have those 5 states
in that order and equal their bodies.

**S4** `jobs.runs.list(...)` with the answer of 3 runs `r-42`, `r-41`, `r-40` (jobs `nightly`, `nightly`, `other`): `list()` sends
`GET /v3/runs` with no query and returns 3 `JobRun` with the ids in the answer's order, each once, each equal to its body;
`list(job_id="nightly")` sends exactly `job_id=nightly`; `list(state="running")` sends exactly `state=running`; `list(limit=2)`
sends exactly `limit=2`; `list("nightly", state="failed", limit=5)` sends exactly those three. When the server sends 3 items
for `limit=2`, the SDK returns the first 2.

**S5** For each of the 7 states `s`, `list(state=s)` sends `state=<s>` exactly as given, and returns the runs of the answer, whose
states are `s` (the endpoint's function answers 2 runs of the state in the query); `list(state=None)` and `list(job_id=None)`
send no `state` or `job_id`. `list(state="done")`, `list(state="RUNNING")`, `list(state="")`, `list(limit=0)`, `list(limit=-1)`,
`list(limit=True)`, `list(limit="5")` and `list(job_id="Bad_Id")` raise exactly `ValidationError` with 0 requests and 0
connections.

**S6** A list answer of two pages (2 runs and `next_page_token`, then 1 run): `list()` returns 3 `JobRun`, 3 distinct ids, 2
requests, the second with `page_token` set to the token.

**S7** `jobs.runs.cancel("r-42")` against `POST /v3/runs/r-42:cancel` answering `200` with the run in state `cancelled`, called
twice: both return `None`, 2 requests, body `{}`. `jobs.pause("nightly")` and `jobs.resume("nightly")` against `POST
/v3/jobs/nightly:pause` and `:resume` (answer `200 {}`) return `None`, one request each, body `{}`.

**S8** `wait("r-42")` with answers `running` then `S`, for `S` in `succeeded`, `failed` (exit 3), `cancelled`, `skipped`: returns the
run in state `S`, equal to the body, no exception, exactly 2 requests. With the endpoint answering `pending`, `unknown` or
`running` for ever, `wait("r-42", timeout=2.5)` raises exactly `WaitTimeoutError` after at least 2.4 s and at most 6 s with at
least 2 requests (`pending`, `running` and `unknown` are not terminal).

## Live expectations (L): the cluster above, the SDK reaching the daemon through a recording proxy

The SDK under test talks to a TLS-terminating proxy on this host that forwards every request unchanged to controller m1 with the
admin key and records method, path, query, status and the answer's JSON (never a key or Authorization header). Deploys, the
final cleanup and the independent reads (`raw`) go straight to the daemon, the reads with `http.client`. Jobs (ids prefixed
`pc21-`, image `172.31.247.29:5000/live/busybox:stable`, `stop_timeout="2s"`, `reserved_cpu` and `reserved_memory` defaults):
`man` (manual; `echo manual-run`), `fail` (manual; `echo failing; exit 3`), `sleep` (manual; `sleep 600`), `pend` (manual;
`true`, `requires={"zone": "nowhere"}`, which no machine has, so its run stays `pending`), `sched` (`schedule="1m"`, default
`overlap="skip"`; `sleep 600`). All are deployed in one `cluster.deploy`; the time of its return is `t0`.

**L1 (a manual job runs only through the trigger)** From `t0` until the first trigger of `man`, which is at `t0` + 150 s or later,
a raw `GET /v3/runs?job_id=pc21-man` every 5 s returns 0 runs at every sample (at least 28 samples), and `jobs.runs.list(job_id=
"pc21-man")` and the raw list are empty just before the first trigger. In the same window the scheduled job `sched`, as a
positive control that the window can show a run, has at least one run with `trigger` `schedule` at the last sample.

**L2 (3 triggers)** Three calls `jobs.run("pc21-man")` return 3 `JobRun`, `type` exactly `JobRun`, `job_id == "pc21-man"`, `state ==
"pending"` (as the `201` says), 3 distinct ids, each equal to the `id` of the `201` answer the proxy recorded for that call
(status 201), with `trigger == "manual"`. Immediately after, `jobs.runs.list(job_id="pc21-man")` returns exactly those 3 ids,
each once, and so does the raw list (as a set, 3 entries); every triggered id is in the raw list of the daemon. After
`jobs.runs.wait` of each (timeout 120 s) every one is `succeeded` with `exit_code == 0` and `finished_at` set. The daemon fills
`usage` of a finished run some time after the end (`api/v2/runs.rs` `run_usage`), so the comparison below is made when the
raw `usage` of all 3 is complete (`usage.complete` true), or 60 s after the last one finished, whichever comes first; then for each
`jobs.runs.get(id) == ` its entry in `jobs.runs.list(job_id="pc21-man")` (dataclass equality) and `get(id)` equals the raw `GET
/v3/runs/{id}` of the daemon (`matches`), and the list entries equal the raw list entries (`matches`).

**L3 (get sends a request every time)** Five calls of `jobs.runs.get(id)` on one finished run make exactly 5 `GET /v3/runs/{id}`
requests at the proxy, 1 per call, and each answer is read (5 results equal the raw answer). For all runs `jobs.runs.list()`
returns at that moment that are terminal and finished at least 60 s before (`usage` of younger ones may still be filled in
by the daemon between two reads): `get(run.id) == entry` for every one (the number compared and the number left out as too young
are reported).

**L4 (failed run, wait)** `jobs.run("pc21-fail")` then `jobs.runs.wait(id, timeout="2m")` returns without raising a `JobRun`
with `state == "failed"` and `exit_code == 3`; it equals the raw answer; `type` is `JobRun`, `job_id == "pc21-fail"`.

**L5 (running, cancel)** `jobs.run("pc21-sleep")` twice (runs A and B): each is `running` within 120 s (read with `jobs.runs.get`).
With both running, `jobs.runs.list(state="running")` contains A and B, sent with `state=running` (proxy), every item has state
`running`, none of the succeeded runs of `man` and the failed run of `fail` is in it, no `pending` run (the `pend` run, started
earlier, is in the `pending` list and not in this one), and its ids and order equal the raw answer of the same request;
`list(job_id="pc21-sleep", state="running")` has exactly A and B. `jobs.runs.cancel(A)` returns `None`; the proxy shows `200`
with a run whose id is A; `jobs.runs.wait(A, timeout="2m")` returns state `cancelled` without raising; the raw answer has
`state` `cancelled`, `exit_code` null, `finished_at` not null and `message` not null; a second `cancel(A)` returns `None` and
the run is the same afterwards (equal to the first read of the cancelled run in every field, `usage` aside, which the daemon may fill in); within 60 s no container whose
name contains A is left on any of the 4 machines (`docker ps -a` in each machine's container). `B` stays `running`, as `get`
shows after the cancel of A.

**L6 (each of the 7 states)** For `s` in the 7 states, `jobs.runs.list(state=s)`: the proxy shows the request with the query `state=<s>`
exactly (and no other parameter); the result is a list of `JobRun`, every `state == s`, ids and order and fields equal to the raw
answer of the same request; the list is not empty and contains the run that was made for the state: `succeeded` the 3 `man`
runs, `failed` the `fail` run, `cancelled` A, `running` B, `pending` the run of `pend`, `skipped` a run of `sched` skipped by the
overlap rule (`trigger` `schedule`; it appears by `t0` + 300 s or the state is "not observed"), `unknown` a run of the
`sleep` job on a machine whose container is paused (see L8). A straight raw read `GET /v3/runs?state=<s>` by my own client,
taken right after, contains every id of the SDK list (equal as a set for `succeeded`, `failed` and `cancelled`; contains for the
other four, because those can change while I read). The total of runs listed over the 7 states equals the number of runs of
the unfiltered raw list at the end of the part (every run is in exactly one state list; counted once the clock-driven job
`sched` is paused, below).

**L7 (limit)** With at least 7 runs in the cluster: `jobs.runs.list(limit=2)` returns exactly 2 runs; the proxy shows `limit=2`;
the raw answer of that request holds 2 items; they equal the first 2 items of the raw unlimited list (newest first) of my own
client taken right after; `list(job_id="pc21-man", limit=1)` returns 1 run, the newest of the 3 `man` runs by `created_at`
(ties by id, descending); `list(job_id="pc21-man", limit=100)` returns the 3; `list(limit=1000)` returns as many as the raw
unlimited list holds.

**L8 (unknown)** After A and B, a third run C of the `sleep` job is started; when it is `running`, the container of the
machine named in its latest attempt (`attempts[-1].machine_id`, which ends in the machine's number) is paused with `docker pause`
(if that machine is m1 the proxy and my own client go to m2 for the rest; never a machine that is both the upstream and the
paused one). Within 240 s after the pause the raw state of C is `unknown`; `jobs.runs.list(state="unknown")` then contains C.
The machine is always unpaused afterwards (`finally`). What C does after the unpause is not judged. If `unknown` is not reached
within 240 s that is reported as not observed.

**L9 (pause and resume)** `jobs.pause("pc21-sched")` returns `None`, the proxy shows `200`, `jobs.get(...).paused` is True and the raw
`paused` is true; the job is paused after its second occurrence and the first skipped run has been seen; `jobs.resume("pc21-sched")`
returns `None`, `200`, `paused` false on both reads. (Their effect on scheduling is not what this record judges.)

**L10 (what the SDK does with ids)** For every run id the live part triggered, the id of the SDK result equals the id of the
`201` answer, and `jobs.runs.wait(run.id)` of the triggered result polls `GET /v3/runs/<that id>`: the proxy shows requests with
that path for the whole wait and none to `/v3/runs/pc21-man` or any other job id.

## Negative control

An SDK copy (`cp -rL sdk/python/src`, patched in the copy only) whose `JobCollection.run` builds the result from the `201`
answer with its `id` replaced by the job's id (`JobRun._from_wire({**data, "id": job_id})`), that is a result named after the
job instead of the run. The same `check.py` (scripted and live) must fail: S1 (`id == "r-42"`), S2 (the wait polls
`/v3/runs/nightly`, answered 404 by the endpoint, so `NotFoundError`) and live L2 (3 triggers return the same id, not the ones
the proxy saw), L5 and L10. `git status --short sdk daemon` must be empty afterwards.

## Not judged here

What the daemon schedules, when, and the retention of finished runs ("Which runs exist, and when, is the daemon's
guarantee"). Only that the SDK returns what the daemon reports.
