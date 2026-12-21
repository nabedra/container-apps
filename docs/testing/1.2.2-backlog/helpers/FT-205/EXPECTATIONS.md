# FT-205: expectations, readings and bounds, fixed before the counted run

Written and committed before any counted trial. A development pilot of the harness (setup, one attached
rollout, one trial per variant, mechanics only) may precede the counted run; its numbers are not used.

## Readings (1.1 name -> 1.2.2)

| The record says | Read as |
|---|---|
| In-process cluster | The live cluster of 3 controllers (m1, m2, m4) and 1 worker (m3), as decided for in-process records |
| A 4-pod app | `App(..., scale=4)` `ft205-a4`, deployed with `cluster.deploy(app)` (one deploy, one revision) |
| A 3-app batch | `cluster.deploy(b1, b2, b3)`, one `POST /v3/deploy`, one revision. The record gives no pod count: 2 pods each |
| `cluster.close()`, leaving the `with` block with an exception | `Cluster.close()` and `Cluster.__exit__` with an exception. Trials 1, 3, 5 of (a) call `close()`, trials 2 and 4 leave a `with` block with an exception |
| `nca app deploy -f app.json` | `nca deploy -f FILE --wait 10m` (README table, row IDM-201: "the command is `nca deploy -f`"); FILE is `{"resources": [{"kind": "app", "spec": ...}]}` |
| `crons.runs.logs(follow=True)` | `jobs.runs.logs(run_id, follow=True)`; the CLI form is `nca job run logs RUN -f` |
| `watch()` | `cluster.watch(events=..., cursor=...)`; the CLI form is `nca events -f` |
| History gains exactly one revision | `cluster.apps.history(app)` of each deployed app gains exactly 1 entry, and `cluster.status().revision` rises by exactly 1 per deploy call (2 per trial: the 4-pod app, then the batch). README row PYCOR-031 |
| "The daemon's open stream count" | The daemon has no gauge. Read as the number of ESTABLISHED TCP connections whose peer is the client's address, with local port 7400, summed over the four machines, each second, from `ss` inside the machine containers. The API is HTTP/1.1 only (`daemon/src/auth/mod.rs` ALPN) and a stream request is sent with `Connection: close`, so one stream is one connection. The client's idle pooled connections count too, and they also end with the client. Baseline: the count before the client starts (0 for the client's address). Secondary, reported only: every ESTABLISHED connection with port 7400 on each machine (relays between machines and Raft included) |
| Network cut of the client | `docker network disconnect` of the client container from the cluster's network, the client process left running; no packet reaches the daemon and no RST comes back. Nothing is done on the host |
| No other app restarted | The two bystander apps `ft205-s1` (2 pods) and `ft205-s2` (1 pod), deployed once, never again: same pod ids and generation before and after, and no `pod.*` or `app.*` event naming them in the window of the trial |

Not covered by any table: the pod count of the batch apps (chosen), the stream mix (chosen, below), and how many trials of (a) use `with`.

## Procedure per trial (one new image tag per trial, all five apps move from tag n-1 to tag n)

1. Wait until the 1 minute load average is below 8 (every 30 s, at most 30 min; then run anyway and say so). `uptime` at start and end.
2. Steady: every app has exactly its scale of pods, all ready, one image. A manual run of `ft205-job` is started and running.
3. Client (SDK in the client container, or `nca` CLI in a second container) opens 10 streams: 5 log follows (`apps.logs` of `ft205-a4`, `ft205-b1`, `ft205-s1`, and two of the job run's logs) and 5 watches (types: all, all, `app.*`, `pod.*`, `app.*`+`pod.*`).
4. The client deploys the 4-pod app, then the batch, to tag n and starts `wait_ready` on both receipts. Commit time = the time the receipt came back (observer: the first poll that sees the new revision).
5. After a seeded delay of 3 to 15 s after the commit, and while an observer read shows at least 1 pod of the five apps still on the old image, the disconnect is issued: (a) `close()` or `with` exit, (b) `kill -9` of the client process, (c) network cut, (d) SIGINT to the `nca deploy` processes (and to the ten stream processes of the CLI container). One trial per variant is an attached baseline: nothing is disconnected, `wait_ready` returns, then the client closes.
6. An observer on another controller reads the pods of the four apps and both deployments every second until all pods are new or 240 s have passed. Streams are sampled each second until the client's connection count is 0 or 150 s after the disconnect.
7. Checks, then the 5 watch cursors are resumed.

Order: 5 rounds; each round runs the baseline and (a), (b), (c), (d) once in a seeded random order. Master seed 205; trial seed = 205000 + trial number; the seed picks the order, the controller the client uses (m1, m2 or m4; the leader is read and written down), the delay and the stream details. Run the trial again with `driver.py --only`.

## Expectations (each is checked per trial by `analyse.py`)

E1. For the 4-pod app and for the batch separately: time from the commit to the first observer read where every listed pod of the app runs the new pinned image, is ready, and the number of pods equals the scale and no old pod is listed, is at most (median of the 5 attached trials of the same rollout, from the same commit definition) + 30 s. The maximum of the 5 attached trials + 30 s is reported next to it.
E2. Neither deployment is ever `failed`, `superseded` or `stopped` in any read, and both end `ready`.
E3. Each of the 4 apps' history has gained exactly 1 entry; the cluster revision has risen by exactly 2.
E4. The bystanders have the same pod ids and generation, and no `pod.*` or `app.*` event names them in the window. No `pod.failed` event in the window. Each rolled app ends with exactly its scale of ready pods. Exactly one `app.updated` event per rolled app in the window.
E5. Streams: with the 10 streams open the client's connection count is at least 10; it is 0 at most 30 s after the disconnect was issued (after the client closes, for the baseline).
E6. For each of the 5 watches, `watch(events=types, cursor=last)` where `last` is the last id the client got, delivers exactly the events a page read `GET /v3/events?cursor=last&types=...` lists, in the same order, none missing, no `cursor_expired`. With no filter the ids are consecutive. In a trial with a disconnect the unfiltered and the `pod.*` watches must deliver at least one event (pod events go on while the rollout goes on); the `app.*` watches may deliver none, because the only `app.*` event of a rollout is `app.updated` at the commit.
    Amendment made after the pilot and before the counted run: the first text required at least one event on each of the 5 watches, which no run can meet for `app.*` (no such event follows the commit) nor for an attached trial (the watches saw everything). The pilot only showed that the requirement was impossible; the equality with the page read is unchanged.
E7. At the moment of the disconnect at least 1 pod was still on the old image (the observer read before, and a second read directly after the action).
E8. (d) only: after SIGINT none of the 12 `nca` processes of the CLI container is still alive within 5 s.

A trial passes when E1 to E7 hold (E8 too for (d)). The record passes when 5 of 5 trials of each of (a), (b), (c), (d) pass.

## Negative control

The build `mut-FT-205` (`cancel-on-disconnect.patch`, on `d5f7f1a8`): when the TCP connection that carried a `POST /v3/deploy` closes, the daemon commits `SetRolloutState failed` for every pod of the apps the connection deployed. The same `driver.py` and `analyse.py` run variant (b) 5 times on a cluster of that build, with the same bounds (the median of the attached baselines of the product run). The control must fail E1 in all 5 trials; it should also fail (a) and (c) if they were run, but only (b) is required and run.
