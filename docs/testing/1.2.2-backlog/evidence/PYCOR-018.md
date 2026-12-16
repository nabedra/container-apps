# PYCOR-018: runtime operations never overwrite declarations

Record: `apps.start`, `apps.stop`, `apps.restart` and `apps.metrics_push` send only the operation, so they cannot revert a declaration another client committed in between. The suspension flag, an autoscaled count and a rollout generation are runtime state, separate from the declaration.

## What was run

- Commit `5fe81676` of branch `bl/PYCOR-018` (head of `backlog/1.2.2` when the branch was made). Python SDK tree `sdk/python/src` = git tree `8a3b82ba2467`. `daemon/src` is identical to commit `99c364ed`, from which the binary was built.
- Binary `~/nca123/rel/nca-99c364ed`, sha256 `92e7d313cb29297ff31ef4b423386cbb0046036c029cef405fe4ca75c5f4f6e9` (`nca 1.2.2`). Python 3.14.4, Docker 29.1.3, OpenSSL 3.5.5.
- Reading table of the README applied: `App(pod_spec=...)` is the flat `App`, `apps.deploy` is `cluster.deploy`. Nothing else changed. The record's `AppStatus.generation`, `AppStatus.stopped` and the `Deployment` action `restarted` exist under those names in the 1.2.2 SDK.
- Scripted part: `helpers/shared/endpoint.py` (HTTPS, test CA, logs every request with its exact body). Live part: the fixture cluster of `~/nca123/bin/live` with prefix `nca-bl-pycor018`, subnet `172.31.238`: 3 controllers (m1, m2, m4) and a worker (m3), each a systemd container with its own Docker, all on the binary above. Client A talks to m1, client B to m2, a third reader C to m4.
- Load: `uptime` at the start of the work `18:12:56 load average 12.57, 9.37, 9.91`; scripted run `18:17:56 30.98, 23.06, 15.52`; full live run `18:22:44 25.62` to `18:31:15 15.24`; Z rerun `18:34:45 15.91` to `18:37:40 23.54`; control `18:38:49 14.22` to `18:42:51 37.81`; end of the work `18:43:38 26.10, 22.55, 18.97`. The laptop is shared by about ten other clusters. No bound of this record is a time, so the load decides nothing except that a wait could have been too short; no wait ran out.

Rerun command: `up.sh`, then `run.sh scripted`, `run.sh live`, `run.sh control`, then `down.sh` (all in `helpers/PYCOR-018/`). The expectations are the docstrings of `scripted.py` and `live_check.py`, written before the runs; they were not changed afterwards (see "Reruns").

## Sentences of the pass criteria

### 1. Scripted endpoint: the bodies of `stop`, `start` and `restart` hold no `pod_spec`, env, image or scale field (observed true)

`helpers/PYCOR-018/scripted.py`, 10 rounds of the four operations, each preceded by `apps.get` of the same app on the same client (so the client holds a declaration it read earlier: image `registry.example.com/secret-image:9`, env `MARK=marker-value-77`, `scale=4`, a command, `reserved_cpu=0.5`). Result: 211 checks, 0 failed (assets `scripted/summary.json`, `scripted/request-log.jsonl`, `scripted/operations.jsonl`, `scripted/run.log`).

- One request per operation (40 of 40): a `POST` to `/v3/apps/scripted-app:stop`, `:start`, `:restart` or `/v3/apps/scripted-app/metrics`, empty query.
- The body of `stop`, `start` and `restart` is exactly `{}` (30 of 30), 2 bytes, `Content-Length: 2`.
- No key of the declaration (25 names, among them `id`, `image`, `env`, `scale`, `command`, `reserved_cpu`, `MARK`, plus `pod_spec`, `spec`, `declaration`, `resources`) appears at any depth of any body (40 of 40), and the bytes of every body contain none of the image name, the env value and the command (40 of 40).
- The whole log of 81 requests (40 `apps.get`, 40 operations, 1 `GET /v3/info`) has no request to `/v3/deploy` and no `PUT` or `PATCH` to `/v3/apps` (E6).
- Recorded: the operations carry no `If-Match` header and each carries an `Idempotency-Key`.

### 2. Scripted: the body of `metrics_push` holds only the app id (in the path), the metric name, the value, the optional pod id and the optional timestamp (observed true)

10 pushes, rotating the four forms (none, `pod_id`, `timestamp`, both). The body is exactly `{"name", "value", "pod_id", "timestamp"}` with the values given; `pod_id` and `timestamp` are `null` when not given and the timestamp is integer milliseconds (10 of 10). The same E2, E4, E5 checks hold for them.

### 3. Scripted: a `restart` answer with action `restarted` returns that action (observed true)

The endpoint answered `action: "restarted"`; `apps.restart` returned a `Deployment` with `action == "restarted"`, `app_id == "scripted-app"`, no `changes` (10 of 10). The live run (sentence 9) shows the same on the real daemon.

### 4. Live, 10 runs: A reads the app, B deploys an env change, A calls `apps.stop`: the app has B's env and is stopped (observed true, 10 of 10)

Group X, `live_check.py`, 10 apps (`pcx-01` to `pcx-10`), 5 at a time, `scale=2`. Per run: deploy env `MARK=a` and wait ready; A reads the app (`MARK=a`); B deploys `MARK=b` (action `updated`), ready, generation 2; A calls `apps.stop` while holding the `MARK=a` App. After the stop (stopped and no pod running within 1.0 to 4.6 s of the call) the declaration read from A, B and C is B's: `env == {"MARK": "b"}` and the whole `to_dict()` equals the one B read after its deploy (10 of 10 each); `AppStatus.stopped` is true on all three; `AppStatus.revision` is the revision of B's deploy (for example 6 for `pcx-01`) and the app's history is unchanged by the stop (`facts.json`: `history` equals `history_after_stop` in every run).

### 5. An identical redeploy leaves `apps.status().stopped` true and starts no pod (observed true, 10 of 10)

B redeploys the same declaration: `Deployment.action == "unchanged"` (10 of 10). For 20 s (20.1 to 20.6 s measured) A, B and C are polled every second, 57 to 60 polls per run: `stopped` true, `running_pods` 0, `ready_pods` 0, `AppStatus.revision` unchanged, `apps.pods` empty, 0 deviations. The Docker watch ran on all four machines (a `docker ps -a` sweep every 0.4 s plus the container create and start events): 38 to 41 sweeps per machine inside each window, no container of the app in state running, created or restarting in any sweep and no create or start event for it (10 of 10). Each window lasted at least 20 s against the 15 s asked.

### 6. `apps.start` makes it ready (observed true, 10 of 10)

After `start`, within 12.1 to 13.3 s: `stopped` false, state `ready`, `ready_pods == 2`, `desired_pods == 2`; the declaration read from A, B and C still equals B's (`MARK=b`); the app revision still the one of B's deploy.

### 7. Group Y (the lead's extra, from the record's SPEC): a changed redeploy of a stopped app does not resume it (observed true, 10 of 10)

Group Y, 10 apps (`pcy-01` to `pcy-10`): deploy `MARK=a`, `scale=2`, A reads it and stops it; B deploys `MARK=c` and `scale=3` (action `updated`, revision grew). For 20 s (60 polls per run): `stopped` true, 0 running, 0 ready, `desired_pods == 3` (the declared count is kept while stopped), the app revision constant and `apps.pods` empty; Docker watch 41 sweeps per machine, no container of the app seen and no create or start event (10 of 10). The declaration is `MARK=c` on A, B and C. `apps.start` then gives `ready_pods == 3`, `desired_pods == 3` within 12.1 to 14.2 s, env `MARK=c` (10 of 10). This shows that a fixed `scale` changes by a redeploy and that stop and start did not change the count.

### 8. An autoscaled app held at 3 pods by a pushed metric, redeployed identically: still 3 pods and the same revision (observed true, 10 of 10 in the rerun and in the first run)

Group Z, 10 apps (`pcz-01` to `pcz-10`): `Autoscale(min=1, max=5, rules=[Metric.custom("load", target=1, aggregation="total", source="external", max_age="60s")], scale_up_cooldown="5s", scale_down_cooldown="5m")`, port none. A thread pushes `load = 3` every 5 s from the deploy to the end of the window (16 to 18 pushes per run in the rerun, none failed, longest gap 5.4 to 7.0 s, far below the 60 s `max_age`, so the sample's age never decided the count). The first deployment was ready after 25.8 s in the rerun (18.1 s for `pcz-01` of the first run); at that moment, or within 1.5 s, the app was at `desired_pods == 3`, `ready_pods == 3`, state `ready`. Then B redeployed the identical declaration: action `unchanged` (10 of 10). For 60 s (60.4 to 61.3 s), A, B and C polled every 2 s (75 to 90 polls per run): `desired_pods` 3, `ready_pods` 3, state `ready`, the revision and the generation as before the redeploy, and the pod ids on C exactly the three before (for `pcz-01` of the rerun: `pcz-01:0:1080`, `pcz-01:1:1093`, `pcz-01:2:1093`). The declaration was unchanged. The Docker watch: no container of the app was created or started inside the window (events), and in every 2 s bin (30 or 31 per run) the four machines held exactly 3 running containers of it, 121 to 125 sweeps per machine.

### 9. `apps.restart` increases `AppStatus.generation` by 1 with the same revision (observed true, 10 of 10)

Group X, after the start: `apps.restart` returned a `Deployment` with `action == "restarted"` and `app_id` the app (10 of 10). The status read right after the call: generation 2 to 3 (+1) and revision unchanged (10 of 10, for example generation 2 to 3 at revision 6 for `pcx-01`). The deployment was ready in 24.1 to 28.5 s with 2 ready pods, generation still +1, the revision unchanged and the declaration still equal to B's. (`Deployment.revision` of the restart is a cluster revision, not the app's: for `pcx-01` it was 10, the same as the 10 returned by its no-op redeploy before, while the app's own revision is 6. It was recorded, not judged.)

### 10. Negative control: a build whose `stop` writes the whole spec reverts B's env and fails (observed true)

`mutant.py` copies `sdk/python/src` (`copytree`, no links) and patches the copy: `apps.get` remembers the declaration it returned, `Cluster` gives `apps` a reference to itself, and `apps.stop` first runs `cluster.deploy(<remembered declaration>)` and then posts `:stop`. The diff is in `control/live/run.log` and `control/scripted-run.log`. `git status --short sdk daemon` was empty after both runs and `git diff` is empty.

- Scripted part on the mutant: E1 fails for `stop` in 10 of 10 rounds (two requests: `POST /v3/deploy` then `POST ...:stop`) and E6 fails (10 `POST /v3/deploy` among the 91 requests of its log, against 81 and none for the product), so the same checks that the product passes (40 of 40, and 1 of 1) fail; `start`, `restart` and `metrics_push` still pass.
- Live part on the mutant (group X, the same `live_check.py`, 10 runs, same cluster, `control/live/`): `X5 env is B's on A, B and C` 0 of 10 (every reader sees `{'MARK': 'a'}`), `X5 whole declaration equals D_b` 0 of 10, `X5 revision unchanged by stop` 0 of 10 (revision 114 against B's 110 for `pcx-01`: the stop committed a new revision), `X6 identical redeploy is unchanged` 0 of 10 (it became `updated`, as the app had been reverted), `X6 ... same revision` 0 of 10, `X7 revision still R_b` 0 of 10. 60 failed checks of 210. The product passes all of them 10 of 10.

## Reruns

- The first full live run (X, Y, Z) failed 10 checks, all `run raised` at the last check of every Z run: the harness passed a keyword argument named `ok` to `Run.check(name, ok, ...)` (`TypeError: Run.check() got multiple values for argument 'ok'`). That was a fault of the harness, not of the product: every other check of those runs, including every Z3 check about the pods, revision and generation, had passed 10 of 10. I renamed the keyword to `pushes_ok` and reran group Z once (`run.sh live-z-rerun`, `live-z-rerun/`): 80 checks, 0 failed. X and Y were not rerun. The assets of both Z runs are kept.
- The scripted part and the control ran once each. No expectation was changed after a run.

## Not observed, and limits

- No interleaving was randomised: the record says "any interleaving of two clients". What ran is one interleaving (A reads, B commits and rolls out, A stops) 10 times, plus the scripted proof that the request of each operation carries nothing else, which is the reason no interleaving can matter for these four calls. The races that remain (B's deploy racing the stop at the same millisecond, two clients pushing and redeploying) were not exercised.
- `apps.start` was run on stopped apps only. That it resumes "only an explicitly stopped app" (a start of an app that is running or sleeping, or one that `max_runtime` expired) was not tried.
- Autoscaled count: only the identical redeploy was tried while held at 3. A changed redeploy, a stop and start, and a restart of an autoscaled app were not tried, nor a metric push to a fixed-`scale` app ("no other call owns the count" is shown for stop, start and restart on fixed `scale`: 2 pods before and after, 3 after the changed redeploy, but not for `metrics_push`).
- Group Y and the 15-second window are the lead's reading of the SPEC sentence "an identical or changed `deploy` never resumes a stopped app"; the record's pass list names only the identical redeploy.
- `AppStatus.revision` (the app's declaration revision) was used for "same revision"; `Deployment.revision` is a cluster revision and moves with other apps' deploys, so it was not compared across time in the parallel runs.
- The Docker watch looks at containers on the four machines (sweeps 0.4 s apart plus the event stream). A pod that started and was removed in under 0.4 s with no event would not be seen; no such event was seen.

## Product defects

None found.

## Assets

`evidence/assets/PYCOR-018/`: `scripted/` (log, request log of 91 requests, one line per operation), `live/` (X, Y, Z of the first run: `checks.jsonl`, `facts.json`, `summary.json`, `run.log`, `docker-watch.jsonl.gz` with the sweeps and events), `live-z-rerun/`, `control/` (scripted control files) and `control/live/`, `numbers.txt` (output of `summarize.py`).

## Verdict

PASS at the first attempt, no fix needed.

- `stop`, `start` and `restart` send an empty body, and a metrics push sends only the metric. No declaration field goes over the wire.
- Live, in 10 of 10 runs, a stop by a client that read the app before another client changed its environment keeps the new environment. A stopped app stays stopped after an identical and after a changed redeploy, and `start` brings it up with the new environment.
- An autoscaled app held at 3 pods by a metric keeps its 3 pods and its revision through an identical redeploy, 10 of 10. A restart raises the generation by 1 with the same revision, 10 of 10.
- The control whose `stop` writes the whole declaration reverts the other client's change in 10 of 10 runs.
- One group of runs was repeated because of a wrong argument name in the check.
