# SEC-302 expectations (fixed before the first run)

Record (frozen): a run's API key is scoped by event type and dies with the run. PASS text: in-process and live on 3 Docker machines;
a handler image whose script makes two calls with its own key and records the HTTP statuses; a `capacity.needed` run
(infrastructure): invite worker 200 and `apps.deploy` 403; an `app.deployed` run (read): list apps 200 and invite worker 403; statuses
exactly as stated; after the run exits the same key from outside answers 401 within 5 s, also after a timeout kill and after
`docker kill` of the container; two runs of one event (a failed attempt then a retry) use different keys; scanning daemon logs, events and
deliveries for the key values finds zero hits; a mutation granting admin scope must pass deploy and fail the statuses.

## Reading on 1.2.2 (written before the run)

| The record says | Read here as | Covered by a table? |
|---|---|---|
| in-process and live on 3 Docker machines | one live cluster of 3 machines, all controllers (m1, m2, m3; no worker: `capacity.needed` with reason `min` needs none). The in-process half is run live (`briefs/INPROCESS.md`). | the in-process rule only |
| handler run, handler image | a run of a `Job(on=[...], infrastructure=True)`; its pod gets `NCA_EVENT`, `NCA_ENDPOINT`, `NCA_API_KEY` | `Handler(event)` -> `Job(on=[...])`; PYCOR-029 |
| `capacity.needed` run (infrastructure) | the run of the one infrastructure job `sec302-cap` answering `capacity.needed` | yes |
| `apps.deploy` | `POST /v3/deploy` (`cluster.deploy`) | yes |
| invite worker | `POST /v3/machines:invite` with role `worker` (the first of the two issuance steps; the confirmation is a third call and is not made) | no table row; the API of v3.md |
| `app.deployed` run (read) | no such event type exists on 1.2.2 (`app.created`, `app.updated`, ...). An ordinary event job gets the event only, no key (PYCOR-029 reading). The two read-scope calls (list apps 200, invite 403) have nothing to run on and are left out. What is observed instead: an ordinary job on `app.created` runs and its environment has no `NCA_API_KEY` and no `NCA_ENDPOINT` (names only). | PYCOR-029 covers the key; `app.deployed` is in no table |
| valid until the run ends (exit, crash, timeout kill, app removal) | exit 0, exit 1, timeout kill (job `timeout` 40 s), `docker kill` of the container; "app removal" is read as cancelling the run (`jobs.runs.cancel`): in 1.2.2 a job with an unfinished run cannot be removed (EDGE-019 reading). The cancel case is observed as an extra, it is not in the PASS text. | partly (EDGE-019) |
| scope for `machine.*` and `volume.*` | not run: the PASS text names `capacity.needed` and `app.deployed` only. `machine.idle` needs 5 minutes of idle worker and the volume events need a volume handler. | not observed |
| usage rows, prices | none in this record | - |

## What is run

Cluster of 3 controllers, binary `~/nca123/rel/nca-f9505e7c`. One job `sec302-cap` (infrastructure, `on=["capacity.needed"]`, `timeout` 40 s, `stop_timeout` 5 s), an
ordinary job `sec302-ord` (`on=["app.created"]`), a webhook `sec302-w` to the receiver in the client container, `MachineScale(min, max=16)`.
Each scenario makes a new `capacity.needed` event: `MachineScale(min=0)` closes the open shortage, `MachineScale(min=12)` opens a new one (an event at once).
The handler image (python slim + `handler.py`) fetches its plan from the receiver, reports its key (to the receiver, never to a file of the repository) and
makes exactly two calls with it, raw HTTPS: (1) `POST /v3/machines:invite` (worker, 1 use, 30 m), (2) `POST /v3/deploy` of an app `sec302-probe` with `scale=0`.
It reports both statuses and bodies (first 200 bytes), then acts by plan: `hold-ok` (wait for release, exit 0), `hold-fail` (wait for release, exit 1), `hang` (sleep).

| Scenario | Plan per attempt | What ends attempt 1 |
|---|---|---|
| A | hold-ok | release, exit 0 |
| B | hold-fail, hold-ok | release, exit 1; then the retry (new attempt of the same run) ends with exit 0 |
| C | hang, hold-ok | the daemon's timeout kill (40 s); the retry exits 0 |
| D | hang, hold-ok | `docker kill` of the container on its machine; the retry exits 0 |
| E (extra) | hang | `jobs.runs.cancel` of the run |

The key of each attempt is probed from the WSL host against each of the 3 controllers with `GET /v3/machines` (a call a `capacity.needed` run key may make), every 0.25 s.

## Expectations

- E1. Every attempt that reaches its calls (all of A to E) reports invite status 200 and deploy status 403, exactly. A single other value fails.
- E2. While an attempt holds or hangs, its key answers 200 to the probe on each of the 3 controllers (at least one probe each, before the end of the run).
- E3. After the run ends (container `die` event on its machine, read from the machine's Docker; the kill, the exit or the cancel) the same key answers 401 on each of the 3 controllers.
  First 401 minus `die` time is at most 5 s for every attempt of A, B, C, D (the PASS cases: exit, timeout kill, `docker kill`), and for E as an extra. A 401 before the `die` event (cancel) is recorded as it is.
  No other status than 200 (before) and 401 (after) in any probe of any attempt; at the end of the scenarios a last sweep of every key on all 3 controllers answers 401.
- E4. Different keys: all keys of all attempts are pairwise different; in B the key of attempt 1 differs from the key of attempt 2 (same event, same run); the key of attempt 1 answers 401 while the key of attempt 2 answers 200.
- E5. Scan: the full value, the segments of the key (`nca_v1.<meta>.<secret>`; the meta segment is shared by all keys of the cluster) and the prefix `nca_v1.` are searched in: (K1) the event store, every page from each of the 3 controllers; (K2) the journals of the 3 machines; (K3) the webhook receiver's bodies and headers; (K4) `GET /v3/webhooks/sec302-w/deliveries` from each controller; (K5) run records `GET /v3/runs` and run logs from each controller; (K6) the handler's reported statuses and bodies and the first 401 answer bodies; (K7) `GET /v3/tokens` pages; (K8) a backup file (raw bytes). The scanner is shown to find a key in the one place it must be (the receiver's own key capture) and passes its selftest. Zero hits on every label in K1 to K8. Every kind scanned at least 1 item.
- E6. Ordinary job: a run of `sec302-ord` for `app.created` succeeds and its environment has neither `NCA_API_KEY` nor `NCA_ENDPOINT`.
- E7. Negative control: the same binary plus a one-line mutant that gives every run key scope `admin` (`put_run_key` in `daemon/src/state/tokens.rs`). Scenario A only. Pass for the control means: the deploy call returns a 2xx status (the mutant passes deploy), the invite stays 200, and the E1 check on this attempt FAILS (statuses are not exactly 200 and 403).

Not an expectation: no verdict is written by the check. Times are read beside `uptime`; a missed bound by little at load above 14 is reported with the numbers.
