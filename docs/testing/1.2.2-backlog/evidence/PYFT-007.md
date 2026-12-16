# PYFT-007: waits end at their timeout

Python SDK 1.2.2 (admin API v3), `sdk/python/src` of branch `bl/PYFT-007` (base `597dbed4`; the check, `run.sh` and the expectations in the headers of `scripted.py` and `live_check.py` are commit `ff789c16`, committed before the run; `signatures.py`, the assets and this note are on top; no product file changed: `git status --short sdk daemon aws-handler` printed nothing after the control). sha256 over the relative names (from `sdk/python/src`) and bytes of all `*.py` of the package: `190d0dcd0993655b2666686e71628978a4d304b8524dde613799f7c0145123f8`. Daemon: `~/nca123/rel/nca-99c364ed` by path (sha256 starts `92e7d313`, `nca 1.2.2`). The SDK tree differs from commit `99c364ed` in `_transport.py` (the `incompatible_api` text and the masking of wire codes) and `errors.py` (4 lines), none of which touches the waits. Python 3.14.4, OpenSSL 3.5.5, Docker 29.1.3, WSL Ubuntu.

Rerun: `bash docs/testing/1.2.2-backlog/helpers/PYFT-007/run.sh` (about 15 minutes on a quiet host: scripted part 83 s, fleet and enrolment 3 min, live part 529 s, control 130 s; prefix `nca-bl-pyft007`, subnet `172.31.238`, no sudo). The diagnostic `helpers/PYFT-007/resume_check.py` (about 6 minutes) runs on the 4 machines of `~/nca123/bin/live prepare` and `live enroll` (same prefix, subnet and binary): `python3 resume_check.py`, then `live clean`. Raw assets in `assets/PYFT-007/`: `env.txt` (commit, binary, tree sha256, `uptime` at 4 points), `run.log`, `signatures.txt` (the inspection of every public signature), `scripted/` (`run.log`, `scripted.log`), `live/` (`run.log`, `rows.jsonl`, `up.log`, `enroll.log`), `control/` (`mutation.diff`, `tree.sha256`, `run.log`, `rows.jsonl`).

`uptime` (load average 1, 5, 15 minutes; the host is shared with about ten other clusters): start of the session 12.17 (18:45); start of the run and of the scripted part 35.01, 32.08, 22.30 (19:18); start of the live part 10.29, 22.33, 20.32 (19:21); end of the live part 5.37, 8.57, 14.12 (19:30); end of the control 3.78, 7.09, 12.86 (19:32); end of the session about 4. The scripted part ran at a load above 14 and the live part at 10 falling to 5; no bound was missed by a small margin at a high load (see the drain under pause below for the one tight margin).

## What was read and how the record is read

The three waits with today's names are `Deployment.wait_ready`, `jobs.runs.wait` (the record's `crons.runs.wait`) and `machines.drain`. `helpers/PYFT-007/signatures.py` inspects every public method of every class the package exports and of the classes behind `Cluster`: only these three have a `timeout` parameter or a name that starts with `wait`, and `wait_until` (`_common.py`) is called from exactly these three (`_deployment.py:129`, `_jobs.py:106`, `_machines.py:214`, `assets/PYFT-007/signatures.txt`). Not waits for a condition and so not covered here: the `timeout` of `Cluster(...)` (the limit of one request, default `"30s"`) and the private `idle_timeout` of `Transport.stream` (45 s, the silence of a log or event stream).

Reading table of the README: the record's package `TimeoutError` is `WaitTimeoutError` for a run wait and a drain wait, and `DeploymentError` with `state == "timeout"` for a deployment wait. The package no longer has a name `TimeoutError` (`hasattr(nabedra_container_apps, "TimeoutError")` is false). "Exact class" is read as `type(exc) is WaitTimeoutError` (which, by the reading of PYCMP-003, also derives from the builtin `TimeoutError`) and `type(exc) is DeploymentError` (which does not: `except TimeoutError` does not catch a deployment wait). `crons.runs.wait` is `jobs.runs.wait`. A cron run sleeping 600 s is a manual job run of `sleep 600`. The table has no entry for: the stop deadline of the record's "pod ignores SIGTERM for 30 s" (read below), the count "in-process cluster or three Docker machines" (the live part has 3 controllers and 3 workers), and the meaning of "its state" in the message (read below). Nothing was read into a number, bound or duration.

What makes a drain last (API v3, "stop_timeout starts at the termination signal" and `termination_remaining_ms`, "the longest active stop grace" of the drain read; v2.md section 11.4 for the order): a drain ends when the machine holds no pod and no run attempt; a pod's replacement must be ready elsewhere first, the old pod is then retired and gets SIGTERM, and a container that ignores SIGTERM is killed only after its `stop_timeout`. The default `stop_timeout` is 30 s; the check sets `stop_timeout="150s"` and a process that traps and ignores SIGTERM, so the drain cannot end within 20 s, nor within the 51 s of the bound, except through the timeout. (The harness rehearsal measured, for such a pod: replacement ready 2.6 s after the drain call, old pod retired 12.3 s after it, SIGTERM seen 12.4 s after it, `termination_remaining_ms` 149.5 s then counting down, and a drain that ends 0.7 s after the pod exits. So a drain of a machine with a pod cannot end before about 12 s; the "true at 10 s" case therefore drains a machine whose only load is a run attempt.)

## Setup

`fleet.sh up` with 6 machines, then `cluster.py`: controllers m1 (init), m2 (`--ingress`), m4; workers m3, m5 (`pool=d`) and m6 (`pool=spare`, kept for the drains that complete). Machine IDs follow the order of joining (m4 is machine 3), so every name is mapped by address. m4 stays empty and is the endpoint that is paused. Jobs and never-ready apps are placed on m1 and m2 (`requires={"ctl": "y"}`), so nothing of them sits on a machine that is drained or paused; drain apps need `pool=d` so a pod always has the other worker to move to; the selector that places a pod on one worker alone is the label `own=<name>`. A gate (`gate.py`, an HTTP server of the check on the host, reached by the pods through the bridge address) lets a deployment start listening at a chosen instant. The client is the SDK of this clone on the host, attached to m2 (m1 for jobs). The admin key stays in a 0600 file and is never printed.

Conditions that never hold: an app on its default port 8080 whose process is `sleep` (the deployment stays `rolling_out`), a run of `sleep 600`, a drain of a worker whose pod serves on 8080 and ignores SIGTERM (`stop_timeout="150s"`).

## Observations

### Scripted part (`scripted.py`, no cluster): 87 checks, 83 pass, 4 fail

A scripted HTTPS endpoint (`helpers/shared/endpoint.py`, fresh CA) answers as scripted. The 4 failures are one sentence (the message of `wait_ready`, below). The rest:

1. Early answers (28 checks, all pass). For each of the 3 waits, each of `401 unauthenticated`, `403 forbidden`, `404 not_found`, `400 invalid` at the first poll and at a later poll (after 2 answers "not done"; for the drain also as the answer of the `:drain` request) raised exactly `AuthenticationError`, `ForbiddenError`, `NotFoundError`, `ValidationError` with the wire `code`, after 0.00 to 0.01 s (deployment, first poll), 0.08 to 0.13 s (run, first poll), 2.00 to 2.02 s and 2.11 to 2.13 s (their later poll), 2.06 to 2.09 s (drain, first poll: it polls every 2 s), 6.07 to 6.09 s (drain, later poll) and 0.06 to 0.09 s (the answer to the `:drain` request itself), with `timeout="60s"`. The endpoint saw no request after the raise (2.5 s later, 28 of 28).
2. Terminal outcomes (24 checks, all pass). `wait_ready` on `failed`, `superseded`, `stopped` raised exactly `DeploymentError` with `.state` equal and the deployment id in the message, after 0.01 s (first poll) and 2.0 s (third poll); on `ready` it returned. `runs.wait` returned the run for `succeeded`, `failed`, `cancelled`, `skipped` (0.08 to 0.11 s and 2.06 to 2.10 s). `drain` returned on `completed`, raised exactly `WaitTimeoutError` on `failed` with reason `timeout`, and exactly `ConflictError` on `unsafe` and `cancelled`.
3. Forms of the timeout (32 checks, 28 pass, the 4 that fail are the `wait_ready` message). `"20s"`, `20`, `20.0` and `timedelta(seconds=20)` on an endpoint where the condition never holds: `wait_ready` raised exactly `DeploymentError` with `state == "timeout"` and `runs.wait` exactly `WaitTimeoutError` after 20.00 s, 4 of 4 forms each (the run message names the run id and `running` in all 4). `drain` sent `{"timeout": 20000}` for all 4 forms. When the daemon reports `failed` with reason `timeout` 20 s after the request, it raised exactly `WaitTimeoutError` after 20.08 to 20.10 s, 4 of 4, the message naming the machine and `active again`. When the daemon never reports (always `running`) it raised exactly `WaitTimeoutError` after 50.00 s, 4 of 4: the SDK's own bound, the timeout plus 30 s (`_DRAIN_GRACE_SECONDS`, `_machines.py:33`), the message naming the machine and `running`.
4. `timeout=None` (3 checks, all pass). On an endpoint that says "not done" for 65 s: `wait_ready` returned a `DeploymentStatus` after 65.08 s (66 requests), `runs.wait` a `JobRun` after 65.16 s (66 requests), `drain` returned `None` after 68.12 s (35 requests), none raised.

### Live part (`live_check.py`, `assets/PYFT-007/live/run.log`): 143 checks pass, 10 fail

Cluster `nca-bl-pyft007`: three voters, all machines active at the start.

**P1, the three waits on a condition that never holds, `timeout="20s"` and `timeout=20`, 5 runs each (30 runs).**

| Wait | Form | Class raised (exact) | Seconds, 5 runs | Message |
|---|---|---|---|---|
| `wait_ready` | `"20s"` | `DeploymentError`, `state == "timeout"`, 5 of 5 | 20.004, 20.003, 20.716, 20.004, 20.005 | `deployment d-N was not ready within 20s` |
| `wait_ready` | `20` | same, 5 of 5 | 20.004, 20.004, 20.003, 20.005, 20.005 | `... within 20` |
| `runs.wait` | `"20s"` | `WaitTimeoutError`, 5 of 5 | 20.674, 20.003, 20.004, 20.015, 20.003 | `run r-... of job pf7-sleep is still running after 20s` |
| `runs.wait` | `20` | same, 5 of 5 | 20.003 (5 times) | `... after 20` |
| `drain` | `"20s"` | `WaitTimeoutError`, 5 of 5 | 22.705, 22.283, 22.105, 22.147, 22.095 | `draining machine <id> timed out: timed out; it is active again` |
| `drain` | `20` | same, 5 of 5 | 22.108, 22.085, 22.082, 22.098, 20.150 | same |

- Exact class: 30 of 30. After 20 s and before 51 s: 30 of 30 (20.003 to 22.705 s).
- The drains: the app's pod sat on m3 in all 10 runs; no drain was refused (`ConflictError`) and none completed. At the moment the exception was raised `machines.get(m3).state` was `active` and the daemon's drain read was `failed` with reason `timeout` and message `timed out` in 10 of 10. A pod placed on m3 by the selector `requires={"own": "m3"}` was `ready` on m3 in 10 of 10 (3.0 to 8.1 s after the deploy, 3.1 s in 8 of 10).
- The message names what is not done, read as the id and the state. Run: run id and `running` (the state `runs.get` reported right after), 10 of 10. Drain: machine id and `active` (the status read right after), 10 of 10. **Deployment: the message holds the deployment id and the words "was not ready within 20s", not the rollout state; 0 of 10 contain `rolling_out`, the state that `Deployment.status()` and `apps.status()` reported right after.** The state is in the exception: `.state == "timeout"` and `.targets[0].state == "rolling_out"` (10 of 10). I fixed before the run that "its state" means the state is in the message; under the reading "its state is `.state`" this holds.

**P2, a condition made true at about 10 s (9 cases, `timeout="60s"`).** The cause is applied at a chosen instant after the wait begins, and an independent observer (a raw request every 0.2 s to m1) records the instant `T` at which the daemon first reports the condition. Deployment: the process starts listening 9.0 s after. Run: `jobs.runs.cancel` 7.5 s after (the container has a 2 s stop deadline). Drain: the same cancel 6.7 s after, of the only run attempt on m6, which is removed and joined again between two cases. These offsets and the window below come from the rehearsal (see the end).

| Wait | `T` (s after the wait began) | Returned at (s) | After `T` (s) |
|---|---|---|---|
| `wait_ready` #1, #2, #3 | 10.085, 9.999, 9.245 | 10.083, 10.098, 10.042 | -0.002, 0.099, 0.797 |
| `runs.wait` #1, #2, #3 | 9.865, 10.485, 11.081 | 10.024, 11.031, 11.029 | 0.158, 0.546, -0.052 |
| `drain` #1, #2, #3 | 10.014, 10.289, 12.044 | 10.064, 12.086, 12.506 | 0.051, 1.797, 0.462 |

All 9 returned normally (a `ready` status, a `cancelled` run, `None`), none before `T` (the two negative values are the 0.2 s of the observer), none later than 1.8 s after it (the limit is 5 s), all 9 `T` between 9 and 13 s so the window applies, and all 9 returned between 10.0 and 15.0 s (10.024 to 12.506). A drain polls every 2 s, so its returns are at 10.06, 12.09 and 12.51 s.

**P3, the endpoint paused.** The three clients were attached to m4 (a follower; the leader was m1), three waits with `timeout="20s"` ran at once, `docker pause nca-bl-pyft007-m4` 5.0 s in, `docker unpause` once all three had ended (50.1 s after the start). What was raised: `wait_ready` exactly `DeploymentError` (`state == "timeout"`, message `deployment d-N was not ready within 20s`) after 20.001 s; `runs.wait` exactly `WaitTimeoutError` (`run ... is still running after 20s`) after 20.001 s; `drain` exactly `WaitTimeoutError` (`draining machine <id> is still running 30 s after its timeout (20s); check machines.get() before acting on it`) after 50.003 s. Each had a `TransportError` as `__cause__` (`no answer from https://<m4>:7400 ... timed out`). So the bound holds for all three, but the drain's margin is thin: with the endpoint gone the daemon's verdict (which came at 22 s in P1) cannot be read, the SDK ends at its own bound, the timeout plus 30 s, and that was 50.003 s, which is 0.997 s under 51 s. After the unpause the drained machine (m5) was `active` (the cluster reverted the drain while m4 was paused). The check's own line `all machines active: False` after 120 s is a fault of the harness, not of the product: the condition counted m6, which the last P2 drain case had completed and which stays `draining` until it is removed. To see that a paused controller does come back, `resume_check.py` (a separate 4-machine cluster of `live prepare` and `live enroll`, same binary, `assets/PYFT-007/resume/run.log`) paused follower m4 for 45 s: it was `active` before, `suspect` from 10 s of the pause, and `active` again at the first sample 5 s after the `docker unpause`, and stayed so for 180 s.

### Negative control (`control/`): exit 1, 10 failures, all three waits fail

`mutate.py` patches a copy of the package (`cp -rL`, tree sha256 `03f8fb516a71a6ed5965d942c229de37a72e561d4004f1b829d7a362c9bd4e61`): `timeout_seconds` returns `None` (used by `wait_ready` and `runs.wait`) and `machines.drain` sends and keeps no deadline (diff in `control/mutation.diff`, 2 lines). The same P1 check (`timeout="20s"`, one run per wait, the same conditions) on the same cluster:

- `FAIL P1 wait_ready timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.00 s`
- `FAIL P1 runs.wait timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.00 s`
- `FAIL P1 drain timeout='20s' #1 exact class: watchdog: None`, `... window 20 <= t < 51: 120.01 s`, and the machine was `draining` with a drain read `running` (not `active`, not `failed`).

Each wait was still running when the 120 s watchdog (a thread join) ended it. The other 4 of the 10 failures are the message check of each wait (nothing was raised, so there is no message) and, for the drain, `machine active again, drain failed with reason timeout`. The deployment message check also fails in the product (below), so that one is not what the control shows. The product tree was untouched (`git status --short sdk daemon aws-handler` printed nothing).

## Not observed, and limits

- The answers that end a wait early (`unauthenticated`, `forbidden`, `not_found`, `invalid`) and the terminal deployment outcomes were observed on the scripted endpoint only, not on the cluster; `timeout=None` was observed on the scripted endpoint only (65 s, 3 waits), never live.
- The message of `wait_ready` does not name the rollout state (above): the sentence "whose message names what is not done (the deployment and its state ...)" is observed true for the run and the drain and false for the deployment under the reading fixed before the run.
- The drain of a machine whose pod ignores SIGTERM was run with `stop_timeout="150s"`, not the record's 30 s; with 30 s the drain could end at about 12 s plus 30 s, still later than 20 s, but that was not run. The "true at 10 s" drain was of a machine with a run attempt (a pod cannot end a drain before about 12 s); a drain with a pod that ends it was seen once in the rehearsal, not in the reported run.
- A machine that finished a drain stays `draining` until it is removed, so m6 was removed and joined again between the P2 drain cases (new machine ID each time). The drain cases of P1 all ended on m3; m5 was never the target.
- Runs were not repeated 5 times for P2 and P3 (3 cases and 1 case): the record asks for 5 of 5 only for the timeouts. P3 ran the three waits once, together, with a single pause.
- Time bounds under heavy load: the scripted part ran at a load of 35; the live part at 10 falling to 5. Nothing was near a bound at a high load except the drain under pause (50.003 s of 51).
- The first rehearsal of P2 had a drain case that waited its whole 60 s timeout; its cause (a run attempt that exited by itself) was not diagnosed, because the next harness no longer uses a natural exit. It is not part of the reported run.
- Not waits and not covered: the request `timeout` of `Cluster()` and the stream idle timeout.
- Rehearsal: before the reported run I ran each part of the harness once on the same kind of cluster to see that it worked (P1 with 1 run per wait, P2, P3 and the control; the scripted parts A and B). It changed three things, all before the expectations were committed in `ff789c16`: the run and drain causes of P2 became a cancel at a chosen instant (a container that exits by itself is reported between 0.4 and 5.5 s later, and a first rehearsal drain case missed it), the window for `T` in P2 became 9 to 13 s (a first rehearsal had `T` 12.04 s, a poll of 2 s still fitting under 15 s), and the control became the same P1 check on the copy (a first version judged that the watchdog tripped, which is not the check that the product passes). Nothing was changed after `ff789c16`, and the reported run was the first run of the committed harness. No part was rerun.

## Product defect

- `sdk/python/src/nabedra_container_apps/_deployment.py:123-127`: `Deployment.wait_ready` raises at the deadline `DeploymentError(f"deployment {self.id} was not ready within {timeout}", "timeout", ...)`. The message names the deployment and that it was not ready, but not the rollout state, which `seen[0].state` holds at that line (`pending` or `rolling_out`); `targets` carries the app states. Smallest reproduction: `cluster.deploy(App("x", image=..., command=["sleep", "100000"])).wait_ready(timeout="20s")` raises `deployment d-N was not ready within 20s`. The run and drain messages do name the state (`_jobs.py:104`, `_machines.py:209`).
- No other defect. The numeric and `timedelta` forms are echoed as given in the message (`within 20`, `within 0:00:20`), which is correct but unitless; recorded, not judged.

## Verdict

Sentence by sentence (observed true unless stated):

- 3 waits, `timeout="20s"` and `20`, a condition that never holds, 5 of 5 each: the exact package class (30 of 30), after 20.003 to 22.705 s (bound 20 to 51 s): true.
- The message names what is not done: true for the run and the drain (20 of 20); false for the deployment under the fixed reading (0 of 10 name the rollout state; the id is there).
- After a timed-out drain the machine is `active` and accepts a pod placed by a selector: 10 of 10.
- Each wait on a condition made true at about 10 s returns between 10 and 15 s: 9 of 9 (10.02 to 12.51 s), within 1.8 s of the daemon's report.
- With the endpoint paused: bound holds for the three (20.001, 20.001 and 50.003 s); what is raised is the same exact class with a `TransportError` cause.
- Early answers and terminal outcomes: true on the scripted endpoint (52 checks); `timeout=None` waits 65 to 68 s without raising: true on the scripted endpoint.
- Negative control: the three waits are still running at the 120 s watchdog and fail the P1 checks.
- Recommendation: PARTIAL_PASS, for the message of `wait_ready` (and the live-only gap of `timeout=None` and early answers, which were scripted).
