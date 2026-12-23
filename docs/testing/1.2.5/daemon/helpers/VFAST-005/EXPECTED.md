# VFAST-005: what is expected, fixed before the first run

Record: `docs/testing/1.2.5/daemon/rubrics/speed.csv`, VFAST-005. Product under test: `release/1.2.5` at
`982a4fc9` (F). Control: `release/1.2.4` at `573ac3c5`. Both are release builds made on the GitHub runner
(`cargo build --release --locked`), by the `record` workflow. Nothing here is changed after a run.

## Readings

1. **"its not-ready event".** The API (`docs/api/v2.md` 12.2) has `pod.scheduled`, `pod.started`, `pod.ready`,
   `pod.draining`, `pod.stopped` and `pod.failed`, and no event of a pod that only stops being ready. A failing
   readiness check commits no `pod.*` event. What it commits is `app.degraded`: "once, when an app that was
   ready has a desired slot with no ready pod". **The not-ready event is `app.degraded` of the app.** The app
   has 2 pods and only one is made to fail, so the event names that loss. It comes once per `app.ready`, so each
   repetition waits for `app.ready` before the next.
2. **"asks the ingress every 10 ms".** A new request starts every 10 ms whether or not the earlier ones have
   answered (1.2.5 may hold one up to 0.5 s). The measured time ends when the first `200` has been read.
3. **"the last request it receives".** The time at which the failing pod's own server logged the request. The
   pod, the event watch and the client read the clock of one kernel (containers on one runner). Each run checks
   this: every logged receipt must lie between the client's send and the client's read of the answer.
4. **"on machine 2 or 3" and "starts to fail its health check".** Machines 2 and 3 carry the label `pods=yes`
   and both apps `require` it, so no pod is on machine 1, the only ingress: in both parts every pod is reached
   through another machine's ingress. A pod is made to fail by a file in its container; its server then answers
   `503` to `GET /health?probe=ready` and still `200` to `probe=live` and to requests, so it keeps serving and
   is not restarted. The pod leaves traffic only by the readiness check.
5. **"the release build of `release/1.2.4`"** for the control has `nca install` and `nca init` in place of
   `nca setup`; the rest of the bring-up is the same.

## Set-up

The shared fixture `docs/testing/1.2.5/daemon/helpers/shared/`: 3 machine containers (Debian, systemd, own
Docker, 4 CPUs and 4 GiB limit each) on the one runner, all three controllers, m1 from `nca setup` (the
ingress), m2 and m3 joined and then labelled `pods=yes` with `nca machine label`. (Changed after the first
two dispatches, which ended before any measurement: they invited the controllers with `--label`, which the
product refuses, "--label is only for --role worker".) After the cluster has formed, the `FORWARD` policy of every
machine is set to `DROP`, as on a host where Docker sets it. API calls and the event watch go to m1. Client:
`check.py` on the runner, plain HTTP to port 80 of m1, one connection per request. Images are on every machine
before a part starts. Each app has `max_cpu` 1.

The runner is one virtual machine: "3 Docker machines" share its CPUs and kernel, and no packet leaves it.

## Part 1: 40 repetitions, no warm-up

App `vf1-NN` (the fixture's busybox web server, `scale=1`, no health check declared, route `vf1-NN.vf.test`,
HTTP) is deployed; on the arrival of its `pod.ready` event at the watch (`t0`) the client starts asking
`/` with that host name every 10 ms. Value: (first `200` read) minus `t0`. Then the app is removed and the
next repetition waits until no machine holds a container of it. A repetition with no `pod.ready` within 30 s
or no `200` within 10 s counts as over every bound. All 40 are counted.

Expected: nearest-rank p95 (the 38th of 40) at most 300 ms. Every pod on m2 or m3.
Control: the same part, same script: p95 **above** 300 ms. If the control's repetitions get no `200` at all,
the control shows nothing about the bound and is reported as not valid.

## Part 2: 20 repetitions, no warm-up

App `vf2` (`python:3.11-alpine`, `pod.py`, `scale=2`, health `/health`, route `vf2.vf.test`, HTTP). Each
repetition: the client starts asking every 10 ms; after 2 s one pod is made to fail (the two pods in turn);
on the arrival of `app.degraded` (`te`) the client goes on for 5 s and stops; the file is removed and the next
repetition starts 3 s after `app.ready`. Value: (receipt of the last request at the failing pod) minus `te`;
negative when the ingress had stopped before the event arrived. A repetition without `app.degraded` within
40 s, or in which the failing pod received nothing in the 2 s before it was made to fail, counts as over.

Expected: the value is at most 300 ms in at least 19 of 20.

## Load

Before each part the runner's 1-minute load average must be below 8 (wait up to 10 minutes, then run and say
so). `uptime` is recorded at the start and end of each part.

## Reported

Minimum, nearest-rank p50 and p95, and maximum of each part, and every sample. Also, not judged: the statuses
of the requests before the first `200`; the time from the deploy call to `pod.ready`; in part 2 the number of
non-`200` answers and the time of the third failing readiness probe against `te`.
