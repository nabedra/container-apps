# SEC-302, second attempt: expectations (fixed before the run)

Record (frozen): a run's API key is scoped by event type and dies with the run. The first attempt (`EXPECTATIONS.md`, `TIMING-EXPECTATIONS.md`) ran on
`nca-f9505e7c`; this one runs the whole check again on `~/nca123/rel/nca-acee3f27` (sha256 starts `70f0b1ce`), built from `acee3f27` of `backlog/1.2.2`, which
contains the fix of #499 (`daemon/src/machine/joblogs.rs`, `daemon/src/machine/reconciler.rs`): while a job attempt runs on a machine, the machine lists
its containers every second and starts a reconcile pass as soon as the attempt's container has exited.
`EXPECTATIONS.md` (E1 to E7, scenarios A to E, scan K1 to K8) and `TIMING-EXPECTATIONS.md` (T1 to T5, 30 keys, probes every 100 ms on 3 voters, load gate)
hold as written, with exactly the changes below and no others. Every bound stays: 5.0 s, at most 0 hits in the scan, 3 voters, 30 keys.

## Changes of the check, and the reason of each

1. **Binary.** `run.sh` and `timing.sh` use `nca-acee3f27` (was `nca-f9505e7c`). New raw data goes to `evidence/assets/SEC-302/rerun/` (`product`, `control`, `timing`);
   the first attempt's data stays where it was.
2. **Invite status 201, not 200** (reading settled by the orchestrator after the first attempt, from the 1.2 specification): a worker invite answers `201`
   (`docs/api/v2.md`, the invite route); the record says 200. E1 reads: invite worker `201` and `apps.deploy` (`POST /v3/deploy`) `403`, exactly, for every attempt that reaches
   its calls; the control's E7 reads: the mutant's deploy is 2xx and the invite stays `201`, and the E1 check on it fails. In `check.py`: `statuses_ok` and E7.
3. **The ordinary run** (the record's "app.deployed run (read): list apps 200 and invite worker 403"; reading settled by the orchestrator, from the 1.2 specification, `plans/1.2.0/jobs.md`,
   the paragraph on the key of a run): on 1.2 only a job declared with `infrastructure=True` receives `NCA_API_KEY`; a job on any other event runs with no key.
   The record's row is therefore judged as: the run of an ordinary job (event `app.created`; there is no `app.deployed` event) has no `NCA_API_KEY` in its environment (E6, unchanged
   from the first attempt: names only, also no `NCA_ENDPOINT`), and its calls without a key are refused `401`. The second half is new in the harness and only adds a row, E6b: the ordinary
   job's handler (`handler.py`) makes the two read-scope calls (`GET /v3/apps`, `POST /v3/machines:invite`) from inside its container with no Authorization header, to the leader's endpoint
   given in an environment variable of the job (`SEC302_ENDPOINT`, not an `NCA_` name), the certificate not verified (the cluster CA is not in the container: it was taken from the run key's
   metadata before). E6b expects both statuses `401` for every ordinary run. The first attempt's rows for the ordinary job (E6, the status of `/v2/apps`) are kept as they were.
4. **Timing part under `briefs/QUIET.md`.** Before each counted part with a bound in time the 1-minute load average is waited down to below 8 (every 30 s, up to 30 minutes, then the part goes ahead and says
   so). `timing.py` does this itself before each case and each run (as in the first attempt). For the main run (`check.py`, whose E3 also has the 5 s bound) the wait is done by the driver script before it starts,
   `uptime` is recorded at its start and end by `run.sh`, and the load is beside every line of the log. Nothing is built during a counted part; the mutant is built before, with `nice -n 19`.
   A part that misses a bound is reported with the load beside it and not run again for that reason.

None to the timing expectation: T1 is the key refused on every controller within 5.0 s of the container's end (negative counts as within), after an exit, after a timeout kill and after
`docker kill`, for each of the 30 keys (10 exit 0, 10 exit 1 attempts [5 runs, both attempts], 5 timeout kills, 5 `docker kill`), probes every 100 ms on each of the 3 voters. T2 to T5 as written.
The "voter_ids has 3 members" check of T4 stays.

## Reading of the other words of the record (unchanged from `EXPECTATIONS.md`)

In-process and live on 3 Docker machines: one live cluster of 3 controllers for the statuses and the scan (the in-process half is run live); the timing part runs on 3 controllers and 1 worker.
Valid until the run ends: exit 0, exit 1 (then a retry), timeout kill, `docker kill`; "app removal" is read as cancelling the run, observed as an extra. `machine.*` and `volume.*` events are not run
(the PASS text names `capacity.needed` and the ordinary run only). Negative control: the one-line mutant `run-key-scope-admin.patch` (scope `Admin` in `put_run_key`) built from `acee3f27`, scenario A only.

## Not expectations

No verdict is written by the check. Times are read beside `uptime`.
