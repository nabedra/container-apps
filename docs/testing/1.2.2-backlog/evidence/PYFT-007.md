# PYFT-007: waits end at their timeout

Second attempt. Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYFT-007` with the fix of #364 merged (`origin/backlog/1.2.2` at `3f6f63ae`). The check, its changes and its expectations are commit `fe24b36b`, committed before the run (the expectations are in the headers of `scripted.py` and `live_check.py`); the raw data and this note are on top. No product file changed: `git status --short sdk daemon aws-handler` printed nothing after the control, and `git status` shows only the new `assets/PYFT-007/rerun/`. sha256 over the relative names (from `sdk/python/src`) and bytes of all `*.py` of the package: `3f53663ef7e6f5784585d22b1d1d9f1f62d921cab925ace0c977b4d87bea7bbf`. Daemon: `~/nca123/rel/nca-99c364ed` by path (sha256 starts `92e7d313`, `nca 1.2.2`), built from `99c364ed`; the daemon source of the branch head is newer than that commit, the binary that ran is the one named. The SDK tree differs from commit `99c364ed` in `_deployment.py` (the #364 message, 4 lines), `_transport.py` (the account of free resends, the `incompatible_api` text, the masking of wire codes), `_common.py` (`check_opaque_id` refuses `.` and `..`), `errors.py` (4 lines) and `_machine_scale.py` (`remove(if_version=)`); none of them changes when a wait ends. Python 3.14.4, OpenSSL 3.5.5, Docker 29.1.3, WSL Ubuntu.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYFT-007/run.sh` (about 13 minutes on a host at load 5 to 8: scripted part 82 s, fleet and enrolment about 2 minutes, live part 467 s, control 128 s; prefix `nca-bl-pyft007`, subnet `172.31.238`, no sudo). It writes to `assets/PYFT-007/rerun/`: `env.txt` (commit, binary, tree sha256, `uptime` at 4 points), `run.log`, `scripted/` (`run.log`, `scripted.log`), `live/` (`run.log`, `rows.jsonl`, `up.log`, `enroll.log`), `control/` (`mutation.diff`, `tree.sha256`, `run.log`, `rows.jsonl`). The first attempt's assets stay in `assets/PYFT-007/` (`env.txt`, `run.log`, `signatures.txt`, `scripted/`, `live/`, `control/`, `resume/`); `helpers/PYFT-007/resume_check.py` and `signatures.py` are unchanged.

`uptime` (load average 1, 5, 15 minutes; the host is shared): start 5.12, 8.15, 10.40 (19:48); before the live part 5.58, 7.45, 9.73 (19:52); after the live part 6.20, 6.32, 8.26 (20:00); end of the control 7.42, 6.26, 7.95 (20:02). No bound was missed by a small margin at a load above 14; the one tight margin (the drain under pause, 50.001 s of 51) was at a load of about 6.

## First attempt (history)

On `nca-99c364ed` with the SDK of base `597dbed4`: scripted part 87 checks, 83 pass; live part 143 pass, 10 fail; control exit 1 with 10 failures. Everything held (exact class 30 of 30 after 20.003 to 22.705 s, 9 of 9 "true at 10 s" returns at 10.02 to 12.51 s, the paused endpoint at 20.001, 20.001 and 50.003 s, the control at the 120 s watchdog) except one sentence: the message of `Deployment.wait_ready` at its timeout named the deployment but not its state (`deployment d-3 was not ready within 20s`; 0 of 10 held `rolling_out`, the state `Deployment.status()` reported right after). That is the defect fixed in #364 (`_deployment.py:123-129`: the message now ends with `its last state is <state>`, then `: <rollout message>` when there is one, or `its state could not be read` when no status answer ever came). The 4 scripted and 10 live failures of that attempt were that message (and, in the live part, the harness line `all machines active: False` of P3, which counted the drained spare machine). Not covered then: the early answers and `timeout=None` on the cluster.

## What was read and how the record is read

Unchanged from the first attempt. The three waits with today's names are `Deployment.wait_ready`, `jobs.runs.wait` (the record's `crons.runs.wait`) and `machines.drain`; `helpers/PYFT-007/signatures.py` (first attempt, `assets/PYFT-007/signatures.txt`) inspected every public method of the package: only these three have a `timeout` or a name that starts with `wait`, and `wait_until` (`_common.py`) is called from exactly these three. The request `timeout` of `Cluster(...)` and the private stream `idle_timeout` are not waits.

Reading table of the README: the record's package `TimeoutError` is `WaitTimeoutError` for a run wait and a drain wait, and `DeploymentError` with `state == "timeout"` for a deployment wait (`hasattr(nabedra_container_apps, "TimeoutError")` is false). "Exact class" is `type(exc) is WaitTimeoutError` (which also derives from the builtin `TimeoutError`) and `type(exc) is DeploymentError`. A cron run sleeping 600 s is a manual run of a job with `sleep 600`. The table has no entry for the stop deadline of the record's "pod ignores SIGTERM for 30 s" (the check uses `stop_timeout="150s"`: a drain cannot end within 20 s, nor within the 51 s of the bound, except through the timeout), for "an in-process cluster of 3 controllers or three Docker machines" (the live part has 3 controllers and 3 workers) and for "its state" in the message (fixed before the first run as: the state is in the message). Nothing was read into a number, bound or duration.

## Changes of the check script for this attempt, each written down before the run (headers of `live_check.py` and `scripted.py`, commit `fe24b36b`)

1. P1, deployment message: the first attempt compared the message with `Deployment.status().state` read right after (the same SDK). It is now compared with an independent read, a raw `GET /v3/deployments/{id}` to controller m1 (the client is on m2), and with the fixed product's documented form: the message contains the deployment id and `its last state is <raw state>`, does not say `could not be read`, and starts with `deployment <id> was not ready within <timeout as given>; its last state is <raw state>`. Reason: the documented answer of the fixed product names the state this way; the expectation, the id and the rollout state, is the one of the first attempt.
2. P3: the paused `wait_ready` message must hold the id and `its last state is <state of a raw read before the waits>` (new line, same expectation).
3. P3: the harness line `all machines active: False` counted m6, the spare worker that the last P2 drain case had completed and which stays `draining` until it is removed. The wait for "controller back" now counts every machine except m6, and the line says so. The expectation (the drained machine of P3 is `active` again) is unchanged.
4. New P4 (live early answers), new P5 (live `timeout=None`) and new scripted part E (the three message forms), with expectations in the headers. The control is unchanged except that the deployment case has one more check (11 failures expected, not 10).

## Setup

`fleet.sh up` with 6 machines, then `cluster.py`: controllers m1 (init), m2 (`--ingress`), m4; workers m3, m5 (`pool=d`) and m6 (`pool=spare`, for the drains that complete). Machine IDs follow the order of joining, so names are mapped by address. m4 stays empty and is the endpoint that is paused. Jobs and never-ready apps are placed on m1 and m2 (`requires={"ctl": "y"}`); drain apps need `pool=d`; the selector that places a pod on one worker alone is `own=<name>`. A gate (`gate.py`) lets a deployment start listening at a chosen instant. The client is the SDK of this clone on the host, attached to m2 (m1 for jobs). The admin key stays in a 0600 file; the keys of P4 stay in memory and are never printed or written, and are revoked at the end. Network `172.31.238` was free before the run (`docker network inspect` of every network), and no container, network or volume with the prefix is left (`left with this prefix: containers 0 networks 0 volumes 0`).

Conditions that never hold: an app on its default port 8080 whose process is `sleep` (the deployment stays `rolling_out`), a run of `sleep 600`, a drain of a worker whose pod serves on 8080 and ignores SIGTERM (`stop_timeout="150s"`).

## Observations

### Scripted part (`scripted.py`, no cluster): 93 checks, 93 pass

A scripted HTTPS endpoint (`helpers/shared/endpoint.py`, fresh CA) answers as scripted.

1. Early answers (A, 28 checks). For each of the 3 waits, each of `401 unauthenticated`, `403 forbidden`, `404 not_found`, `400 invalid` at the first poll and at a later poll (for the drain also as the answer of the `:drain` request) raised exactly `AuthenticationError`, `ForbiddenError`, `NotFoundError`, `ValidationError` with the wire code, after 0.00 to 6.06 s (the drain polls every 2 s, so its later poll is at 6 s) with `timeout="60s"`, and the endpoint saw no request after the raise.
2. Terminal outcomes (B, 24 checks). `wait_ready` on `failed`, `superseded`, `stopped` raised exactly `DeploymentError` with `.state` equal and the id in the message; on `ready` it returned. `runs.wait` returned for `succeeded`, `failed`, `cancelled`, `skipped`. `drain` returned on `completed`, raised exactly `WaitTimeoutError` on `failed` with reason `timeout` and exactly `ConflictError` on `unsafe` and `cancelled`.
3. Forms of the timeout (C, 32 checks, all pass; the 4 message checks of the first attempt now pass). `"20s"`, `20`, `20.0` and `timedelta(seconds=20)`: `wait_ready` raised exactly `DeploymentError` (`state == "timeout"`) and `runs.wait` exactly `WaitTimeoutError` after 20.00 s, 4 of 4 each. Messages: `deployment d-1 was not ready within 20s; its last state is rolling_out` (and `within 20`, `within 20.0`, `within 0:00:20`), `run run-1 of job job is still running after 20s`. `drain` sent `{"timeout": 20000}` for all 4 forms and raised exactly `WaitTimeoutError` after 20.06 to 20.08 s (the daemon reports the timeout at 20 s) and after 50.0 s (daemon silent: the timeout plus the SDK's 30 s).
4. `timeout=None` (D, 3 checks). On an endpoint that says "not done" for 65 s: `wait_ready` returned after 65.08 s (66 requests), `runs.wait` after 65.16 s (66 requests), `drain` returned `None` after 68.12 s (35 requests); none raised.
5. Message forms (E, 6 checks, new). `wait_ready` with `timeout="5s"` raised exactly `DeploymentError`, state `timeout`: after 5.00 s with the message `deployment d-1 was not ready within 5s; its last state is rolling_out: pulling image` (last read `rolling_out` with the message `pulling image`); after 5.00 s with `deployment d-1 was not ready within 5s; its last state is pending` (last read `pending`, no message); after 5.55 s with `deployment d-1 was not ready within 5s; its state could not be read` (every status read answered `503 unavailable`). All three equal the expected string.

### Live part (`live_check.py`, `assets/PYFT-007/rerun/live/run.log`): 197 checks, 197 pass

Cluster `nca-bl-pyft007`: three voters and three workers, all active at the start.

**P1, the three waits on a condition that never holds, `timeout="20s"` and `timeout=20`, 5 runs each (30 runs).**

| Wait | Form | Class raised (exact) | Seconds, 5 runs |
|---|---|---|---|
| `wait_ready` | `"20s"` | `DeploymentError`, `state == "timeout"`, 5 of 5 | 20.137, 20.003, 20.006, 20.004, 20.003 |
| `wait_ready` | `20` | same, 5 of 5 | 20.048, 20.320, 20.004, 20.005, 20.378 |
| `runs.wait` | `"20s"` | `WaitTimeoutError`, 5 of 5 | 20.012, 20.003, 20.003, 20.003, 20.216 |
| `runs.wait` | `20` | same, 5 of 5 | 20.004, 20.621, 20.609, 20.003, 20.004 |
| `drain` | `"20s"` | `WaitTimeoutError`, 5 of 5 | 22.758, 22.100, 22.094, 22.115, 22.969 |
| `drain` | `20` | same, 5 of 5 | 22.711, 25.497, 23.500, 22.144, 22.133 |

- Exact class: 30 of 30. After 20 s and before 51 s: 30 of 30 (20.003 to 25.497 s).
- The message names what is not done (the id and the state). Deployment: all 10 messages are `deployment d-N was not ready within 20s; its last state is rolling_out: pod <app>:0:<n>: container running: waiting for the readiness check` (`within 20;` for the numeric form). The state in each (`rolling_out`) equals the state of the independent raw read of `GET /v3/deployments/{id}` to m1 taken right after the raise, 10 of 10 (and the SDK's `status()` read, 10 of 10); each message starts with the documented form, 10 of 10; none says `could not be read`. Run: run id, job and `running` (the state `runs.get` reported right after), 10 of 10 (`run r-... of job pf7-sleep is still running after 20s`). Drain: machine id and the drain's verdict, `draining machine 0000000000000004 timed out: timed out; it is active again`, 10 of 10 (the machine status read right after was `active`).
- The drains: the app's pod sat on m3 in all 10 runs; none was refused and none completed. At the moment the exception was raised `machines.get(m3).state` was `active` and the daemon's drain read was `failed` with reason `timeout` in 10 of 10. A pod placed on m3 by the selector `requires={"own": "m3"}` was `ready` on m3 in 10 of 10 (2.0 to 8.8 s after the deploy, 3.0 to 3.2 s in 6 of 10).

**P2, a condition made true at about 10 s (9 cases, `timeout="60s"`).** The cause is applied at a chosen instant after the wait begins (gate open at 9.0 s; cancel of the run at 7.5 s; cancel of the only run attempt on m6 at 6.7 s), and an independent observer (a raw request every 0.2 s to m1) records `T`, the instant the daemon first reports the condition.

| Wait | `T` (s after the wait began) | Returned at (s) | After `T` (s) |
|---|---|---|---|
| `wait_ready` #1, #2, #3 | 10.302, 10.666, 11.102 | 11.088, 11.119, 11.047 | 0.786, 0.453, -0.055 |
| `runs.wait` #1, #2, #3 | 11.267, 10.083, 10.260 | 11.401, 10.058, 11.032 | 0.134, -0.025, 0.773 |
| `drain` #1, #2, #3 | 12.557, 10.268, 9.846 | 12.398, 12.055, 10.058 | -0.160, 1.787, 0.213 |

All 9 returned normally (a `ready` status, a `cancelled` run, `None`), none before `T` (the three negative values are within the 0.2 s of the observer), none later than 1.8 s after it (the limit is 5 s), all 9 `T` between 9 and 13 s, and all 9 returned between 10.0 and 15.0 s (10.058 to 12.398). The drained machine m6 was removed and joined again between two cases (new machine ID each time).

**P3, the endpoint paused.** The three clients were attached to m4 (a follower; the leader was m1), three waits with `timeout="20s"` ran at once, `docker pause` of m4 5.0 s in, `docker unpause` at 50.0 s. `wait_ready` raised exactly `DeploymentError` (`state == "timeout"`) after 20.001 s with the message `deployment d-40 was not ready within 20s; its last state is rolling_out: pod pf7-pz-dep:0:786: container running: waiting for the readiness check` (the independent raw read before the waits: `rolling_out`); `runs.wait` exactly `WaitTimeoutError` after 20.001 s (`run r-... of job pf7-pz-job is still running after 20s`); `drain` exactly `WaitTimeoutError` after 50.001 s (`draining machine 0000000000000005 is still running 30 s after its timeout (20s); check machines.get() before acting on it`). Each had a `TransportError` as `__cause__`. The drain's margin is thin: with the endpoint gone the daemon's verdict (which came at 22 s in P1) cannot be read, the SDK ends at its own bound, the timeout plus 30 s, 50.001 s, 0.999 s under 51 s. After the unpause the drained machine (m5) was `active`; every machine except the spare m6 was `active` (the changed line: `every machine but the spare m6 active: True; the spare m6 is draining (left by the P2 drain cases)`).

**P4, answers that waiting cannot change, on the cluster (new; 21 checks, 21 pass).** `timeout="60s"`; each raised the exact class with the wire code, between 0.002 and 0.007 s after the call (limit 8 s):

| Answer | `wait_ready` | `runs.wait` | `drain` |
|---|---|---|---|
| `not_found` (admin key; unknown deployment `d-999999`, run `r-0000000000000000`, machine `00000000000003e7`) | `NotFoundError`, `deployment "d-999999" not found` | `NotFoundError`, `run "r-0000000000000000" not found` | `NotFoundError`, `machine 00000000000003e7 not found` |
| `forbidden` | `ForbiddenError`, `workload outside token scope` (deploy key of `app/pf7-ea-a`, deployment of `pf7-ea-b`) | `ForbiddenError`, `outside deploy scope` (the same deploy key, a real run) | `ForbiddenError`, `scope read cannot call POST /v3/machines/{id}` (read key, the real worker m6) |
| `unauthenticated` (a read key that had worked, then was revoked; refused at the first call after the revoke, 0.0 s) | `AuthenticationError`, `invalid or expired credential` | same | same |

The drain case needs no change in the cluster: m6 and its drain read (`completed`, machine 8, `termination_remaining_ms` 0) were identical before and after P4. `invalid` was not made on the cluster (see below).

**P5, `timeout=None` live (new; 12 checks, 12 pass).** The conditions were made true after more than 20 s (the cause at +22.0 s; a fresh m6 for the drain). None raised; all three returned normally, none before `T`, each within 5 s of `T`, and each lasted more than 20 s:

| Wait | Returned | `T` (s after the wait began) | Returned at (s) | After `T` (s) |
|---|---|---|---|---|
| `wait_ready(timeout=None)` | a `ready` status | 22.698 | 23.167 | 0.470 |
| `runs.wait(timeout=None)` | a `cancelled` run | 24.777 | 25.111 | 0.334 |
| `drain(timeout=None)` | `None` | 25.359 | 26.176 | 0.817 |

### Negative control (`control/`): exit 1, 11 failures, all three waits fail

`mutate.py` patches a copy of the package (`cp -rL`, tree sha256 `a5d5508c09df19d9eea24344fab2fc2dd40db91d629f97ae198b94a1b5e9b520`): `timeout_seconds` returns `None` (used by `wait_ready` and `runs.wait`) and `machines.drain` sends and keeps no deadline (`control/mutation.diff`, 2 lines). The same P1 check (`timeout="20s"`, one run per wait, the same conditions) on the same cluster:

- `FAIL P1 wait_ready timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.00 s`
- `FAIL P1 runs.wait timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.00 s`
- `FAIL P1 drain timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.00 s`, and the machine was `draining` with a drain read `running` (not `active`, not `failed`).

Each wait was still running at the 120 s watchdog. The other 5 of the 11 failures are the message check of each wait (nothing was raised, so no message), the documented-form check of the deployment, and for the drain `machine active again, drain failed with reason timeout`; the count equals the 11 written before the run. The product tree was untouched (`git status --short sdk daemon aws-handler` printed nothing). P4 and P5 have no control: the mutant ignores the timeout, which `timeout=None` and the early answers do not exercise.

## Not observed, and limits

- `invalid` was observed on the scripted endpoint only (A, 4 of 4 answers for each wait), not on the cluster: the SDK checks every argument before it sends, and the live early answers are `not_found`, `forbidden` and `unauthenticated`. The terminal deployment outcomes (`failed`, `superseded`, `stopped`) were observed on the scripted endpoint only.
- `timeout=None` was observed live on conditions made true at 22.7 to 25.4 s, never on a condition that never holds (that would not end); the unbounded case is the 65 to 68 s of the scripted part. P5 ran each wait once.
- The drain of a machine whose pod ignores SIGTERM was run with `stop_timeout="150s"`, not the record's 30 s (with 30 s the drain would end at about 12 s plus 30 s, still later than 20 s, but that was not run). The "true at 10 s" drain was of a machine with a run attempt, not a pod (a pod cannot end a drain before about 12 s).
- A machine that finished a drain stays `draining` until it is removed, so m6 was removed and joined again between the P2 drain cases and before the P5 drain. The drain cases of P1 all ended on m3; m5 was the target only in P3.
- Runs were not repeated 5 times for P2, P3, P4 and P5 (3 cases, 1 case, 1 case each, 1 case each): the record asks for 5 of 5 only for the timeouts.
- Time bounds under heavy load: the whole run was at a load of 5 to 8; nothing was run at a load above 14. The drain under pause ended 0.999 s under the 51 s bound; that margin is the SDK's own (the timeout plus 30 s).
- Not waits and not covered: the request `timeout` of `Cluster()` and the stream idle timeout. The messages when a status read fails and the state is `pending` were observed on the scripted endpoint only (E), not on the cluster.
- No rerun of a part: the run was the first of the committed harness, and no part failed.

## Product defects

None found in this attempt. The numeric and `timedelta` forms are echoed as given in the message (`within 20;`, `within 0:00:20;`), which is correct but unitless; recorded, not judged.

## Sentence by sentence

- 3 waits, `timeout="20s"` and `20`, a condition that never holds, 5 of 5 each: the exact package class (30 of 30), after 20.003 to 25.497 s (bound 20 to 51 s): observed true.
- The message names what is not done: the deployment (id and rollout state `rolling_out`, equal to an independent read, 10 of 10), the run (id and `running`, 10 of 10) and the machine (id and the drain's verdict, 10 of 10): observed true.
- After a timed-out drain the machine is `active` and accepts a pod: 10 of 10, and the daemon's drain read is `failed` with reason `timeout`: observed true.
- `Duration` string and numeric seconds are honoured alike: 30 of 30 live, and 4 forms (`"20s"`, `20`, `20.0`, `timedelta`) on the scripted endpoint: observed true.
- Each wait on a condition made true at about 10 s returns between 10 s and 15 s: 9 of 9 (10.058 to 12.398 s), within 1.8 s of the daemon's report: observed true.
- With the endpoint paused, the bound still holds: 20.001, 20.001 and 50.001 s: observed true.
- Before the deadline a wait raises only for `unauthenticated`, `forbidden`, `not_found`, `invalid` or the terminal deployment outcomes: `not_found`, `forbidden`, `unauthenticated` live (9 of 9, within 0.007 s); `invalid` and the terminal outcomes on the scripted endpoint only; no other early raise in any run: observed true, with the live gap named.
- `timeout=None` waits without bound: live, three waits that lasted 23.2, 25.1 and 26.2 s and returned normally; scripted, 65.1 to 68.1 s: observed true for a bound-free wait; the never-ending case cannot be run to its end.
- Negative control: the three waits are still running at the 120 s watchdog and fail the P1 checks, 11 failures: observed.

## Verdict

PASS, on the second attempt. The first attempt failed only because the timeout message of `Deployment.wait_ready` did not name the deployment's state; #364 fixed that, and the message now equals an independent read of the state in 10 of 10 runs. Every sentence of the PASS criteria was observed on a live cluster: the exact class in 30 of 30 runs after 20.0 to 25.5 s, the drained machine active again each time, waits on a condition made true at 10 s returning between 10.1 and 12.4 s, and the bound holding with the endpoint paused. The control that ignores `timeout` ran into the 120 s watchdog in all three waits. The pod that ignores SIGTERM had a stop deadline of 150 s and not 30 s, which makes the drain harder to end and not easier.
