# SEC-302, timing part: expectations (fixed before the run)

Part of the record: "after the run exits the same key from outside answers 401 within 5 s, also after a timeout kill and after `docker kill`
of the container". The first run (`SEC-302.md`) measured this on a host at a load of 10 to 16, without the load gate of timing parts, with probe
rounds 0.3 to 0.9 s apart and on a cluster whose voter set was read as 1. This run measures it again, once, with the gate, probes at 100 ms and
3 voters. Binary `~/nca123/rel/nca-f9505e7c` (sha256 starts `bc55bdb1`); product source read at commit `f9505e7c`.

## How a run's key ends (read from the source before the run)

Path, from the container's exit to the refusal on a controller (an attempt that exits, or is killed from outside):

1. **The machine finds the exit by polling.** The machine reconciler (`daemon/src/machine/reconciler.rs`, `run`, line 1824 on) waits for a view change
   or for `machine_reconcile_interval`, 5 s by default (`daemon/src/lib.rs:471`), then lists the containers (`runtime.list()`) and plans. There is no
   subscription to Docker's events. A container of a job attempt that is `Exited` is reported `Stopped` (exit code 0) or `Failed` (anything else) in that
   pass (`plan`, `reconciler.rs:371-383`). The wait from the container's end to the pass is between 0 and 5 s (any view change that arrives earlier
   starts the pass earlier), plus the time of the listing and of the pass.
2. **The report.** `StatusSender.report` notifies the send loop (`machine/status.rs:649`: a 20 ms pause to collect a burst), which posts to a voter. When the
   post fails the loop retries after `status_retry`, 1 s (`lib.rs:468`), and rotates the voter (`status.rs:614-690`). The voter turns the report into
   `RecordPodDetail` and `RecordJobAttempt` (`status.rs:1232-1250`) and proposes it to Raft (`propose_no_read`): one commit by a quorum, forwarded to the leader
   when the voter is a follower.
3. **The commit revokes the key.** In the apply of `RecordJobAttempt` with a terminal state for a handler run, `revoke_run_keys` deletes the row of the key
   (`daemon/src/state/jobs.rs:1086-1090`, `daemon/src/state/tokens.rs:439`), in the same transaction. `lookup_bearer` (`daemon/src/auth/mod.rs:203`) reads the
   controller's own applied state on each request and no cache or time to live stands between the table and the answer; a controller refuses the key once it has applied
   that entry. A follower applies it once it has learned the commit index: on the next append or heartbeat, `raft_heartbeat` 250 ms (`lib.rs:458`).
4. **Timeout.** The leader's job pass runs every `cron_interval`, 1 s (`jobs/mod.rs:1161-1180`) and, when `now - started_at >= timeout`, commits the attempt
   as `Failed` (`jobs/mod.rs:1034-1036`); the same apply revokes the key, so the key is refused about the timeout (plus up to 1 s) and before the container is
   stopped. The container then gets SIGTERM and `stop_timeout` before SIGKILL (the machine's pass: another 0 to 5 s), so its `die` event comes later than the 401.
5. **Upper bound that does not depend on the report.** A run key expires at its start + the job's `timeout` + 60 s (`state/handlers.rs:399`, `KEY_GRACE_MS`),
   checked by `check_bearer_lifetime` (`auth/mod.rs:238`). For the job of this run (`timeout` 40 s) that is 100 s after the start.
6. **A retry** (`exit 1`, a timeout, a kill) gets a new key at `StartHandlerRun` after the failed attempt was committed (`next_attempt_delay`: 1 s, doubling).

Longest time by design for an exit or a `docker kill`, from the container's `die` event to the refusal on the last controller, when nothing fails:
the polling period 5 s, plus the listing and the 20 ms collection, plus one Raft commit, plus up to one heartbeat (250 ms) for a follower. That is
**about 5.3 s to 5.6 s, above the 5 s of the record**; the design has no timer shorter than 5 s on this path. With a failed post (1 s retry) it is
about 1 s more. For a timeout kill the key is refused before the container dies (item 4). The 5 s of the record is therefore inside the design's own
period; this run measures how often and by how much it is crossed. Nothing is changed in the product.

## What is run

Cluster of 3 controllers and 1 worker (m1, m2, m3 controllers, m4 worker), fresh, on prefix `nca-bl-sec302`, subnet `172.31.236`. All three controllers are voters:
`nca cluster status` `voter_ids` is read after the joins (the run waits up to 5 minutes for 3), before the first case and at the end of the last. Jobs as in the
first run (`helpers/SEC-302/check.py`): the infrastructure job `sec302-cap` (`on=["capacity.needed"]`, `timeout` 40 s, `stop_timeout` 5 s) with the same handler image
(`handler.py`, unchanged); each run gets a new `capacity.needed` event by `MachineScale(min=0)` then `MachineScale(min=12)`. The handler of an infrastructure job is
placed on a controller only (`daemon/src/scheduler/handler_rule.rs:1-5`), never on the worker; the machine on which each container ran is recorded.

The harness (`timing.py`, `timing.sh`) was tried once on a separate cluster, one run of each case, before the counted run (`timing.sh up dry`, `run dry`, no load gate, load 11 to 22).
That showed three faults of the harness, corrected before the counted run: the T5 interval of a timeout kill (empty as first written: now as in T5 below), the timestamps of the events
API (epoch milliseconds, not text), and the run record's own end time was not collected. No expectation was changed after seeing a value; the numbers of that trial are not used.

Cases, a new run each:

| Case | Runs | Plan of attempts | End of attempt 1 | Keys measured |
|---|---|---|---|---|
| exit0 | 10 | `hold-ok` | released by the check, exit 0 | 10 |
| exit1 | 5 | `hold-fail`, `hold-ok` | released, exit 1; the retry follows and is held, then released (exit 0) | 10 (both attempts) |
| timeout | 5 | `hang`, `ok` | the daemon's timeout (40 s) and `stop_timeout` | 5 (attempt 1) |
| kill | 5 | `hang`, `ok` | `docker kill` of the container on its machine | 5 (attempt 1) |

The retry of a timeout or kill run exits 0 at once and is not measured. 30 keys in all.

Per key: three prober threads (one per controller) send `GET /v3/machines` with the key every 100 ms (a fixed schedule, not "100 ms after the answer"; a request
that is slow does not delay the next) from the host, one request per probe on its own connection, from 3 s after the attempt reported its key (and at least 3 s
before the end of the run) until 15 s after the container's `die` event. Per probe the check records the time before the request is written (nanoseconds, after the connection
is made; this is the "send time"), the time of the answer, the status or the error. The check holds the key in memory only.

The end of the run is the `die` event of the attempt's container, read from `docker events` running on the controller (started before the case, nanosecond time of the Docker daemon;
the host, the machines and their Dockers share one kernel clock), with the `kill` events beside it.

Load: before each case and before each run the 1-minute load average is waited down to below 8 (checked every 30 s, up to 30 minutes, then the run goes ahead and says so);
`uptime` is recorded at the start and at the end of each run, and the load at the action and every 2 s through the run.

## Expectations

- T1. For every one of the 30 keys and each of the 3 controllers: the send time of the first 401 minus the `die` time is **at most 5.0 s** (a negative value, a 401 before the container
  is dead, counts as within). Resolution: a value is an upper bound of the change by the probe's spacing, 0.1 s here; no allowance is made for it.
- T2. For every key and controller: no probe with a send time after the first 401's send time answers 200 (no 200 after a 401); every answer is 200 or 401 (a transport error is counted and
  reported, not a status).
- T3. Before the end of its run each key answers 200 on all 3 controllers (at least 1 probe each); after the window all 3 controllers answer 401 to the last probe.
- T4. `voter_ids` has 3 members before the first case and at the end.
- T5. The largest spacing of consecutive send times per key and controller, from 3 s before the earlier of the `die` event and the first 401 to 0.2 s after the later of them (for a timeout kill the 401 comes first), is reported; the run counts as measured at 100 ms when it is at most 0.25 s.
  A larger spacing is a fault of the harness or the load and is reported as such, not as a result of the product.

Reported, not expected: for each attempt the end time the run record gives (`attempts[].finished_at`, epoch ms, the leader's clock at the commit that ends the attempt and revokes the key) minus the `die` event; per case and controller the largest `first 401 - die` and the largest `last 200 - die` with the load at that moment; the timeline of every run with a value above 5 s
(machine's end report, commit, each controller's refusal) from the journals of the four machines, `docker events` and the run's events; the placement of each container.
No verdict is written. The negative control of the first run stands and is not repeated.
