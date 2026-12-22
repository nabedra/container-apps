# VSTART-001: what is expected, fixed before the first counted run

Record: [start.csv](../../rubrics/start.csv). Written before any counted run. A trial of 3 repetitions
(1 warm-up, 2 more) on the build under test showed that the harness works; its numbers are not evidence
and nothing below was chosen from them.

## Builds

| Part | Binary | Product commit |
|---|---|---|
| Under test | `~/nca127/rel/nca-7844ffaf` | `release/1.2.4` at `7844ffaf`, version 1.2.4 |
| Control | `~/nca127/rel/nca-main-e7db1b6f` | `main` at `e7db1b6f`, version 1.2.3 |

The control is the same `run.sh` and `measure.py` with the same parameters on a fresh cluster of the
same shape. Both parts use the Python SDK of this branch. If that SDK cannot talk to the 1.2.3 daemon,
the control uses the SDK of `e7db1b6f` (`VSTART_SDK`), the timing code unchanged, and the note says so.

Order: the build under test first, then the control. One full run of each. A part is run again only for
a fault of the harness itself, once, and the note says so.

## Fixture

- 3 machine containers (`nca-ts-a-*`, control `nca-ts-c-*`), 4 CPUs and 4 GiB each, image
  `nca-live-machine:1`, network `172.31.236.0/24`. All three are controllers. The daemon is installed with
  `nca install` and runs under systemd with its default configuration.
- Image: the nginx manifest PERF-011 used,
  `sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5`, pushed to a registry on the
  cluster's network and pulled by digest on all 3 machines before the daemon starts.
- Declaration: `App("vs-NNN", image=<that reference>, port=80, scale=3)`. CPU, memory, health and all
  else are the SDK's defaults. A new app name in every repetition.
- Client: one Python process on the WSL host (`measure.py`), SDK `Cluster` against m1:7400 with the
  admin key from `nca init`.

## One repetition

1. `docker image inspect <reference>` exits 0 on all 3 machines, and
   `docker ps -a --filter label=nca.alloc` lists nothing on any of them.
2. Read `time.time_ns()` and `time.monotonic()` immediately before `cluster.deploy(...)`.
3. Take the 3 `pod.ready` events of the app from a watch opened before the first deploy. A sample is the
   monotonic time at which the watch handed the event to the reading thread, minus the time of step 2,
   at most 30.000 s. A pod with no Ready event within 30 s is a sample of 30.000 s.
4. On receipt of each event, after its time is taken, the pod's address is read with
   `cluster.apps.pods(app)` and one `curl` GET to `http://<address>:80/` is sent from the machine that
   hosts the pod, through a shell already running there. One attempt, no retry.
5. `cluster.apps.remove(app)`, then poll every 0.2 s until the command of step 1 lists no app container
   on any machine (120 s at most, else the run stops). No other pause is added.

5 warm-up repetitions, then 70 counted: 210 samples. No sample is discarded.

The pods are reachable only from the machines, so the GET is sent from a machine. The clock, the deploy
and the event watch are all in the one process on the WSL host.

## Statistics

Nearest rank over the 210 samples in ascending order: the p-quantile is the sample of rank
`ceil(p × 210)`: p50 is rank 105, p95 rank 200, p99 rank 208.

## Expectations

| Sentence of the record | Observed true when |
|---|---|
| p95 at most 1.000 s | rank 200 of the 210 samples of the build under test is ≤ 1.000 s |
| Pods spread over the machines | each counted repetition's 3 pods are on 3 different machines |
| Healthy cluster of 3 machines with room | 3 machines `active`, 3 voters, before and after the part |
| Ready as delivered by an event watch, time includes the deploy call | by construction, steps 2 and 3 |
| A pod is never reported Ready before its port accepts connections | 210 of 210 GETs of step 4 answer 200, and so do the warm-ups' |
| No image is pulled | `docker events` of each machine, recorded from before the warm-ups, has no image `pull` event in the counted part (or earlier in the run) |
| No container is created for the app before the deploy arrives | step 1 holds before every repetition; each app has exactly 3 container `create` events that carry its `nca.alloc` label, all at or after the wall time of step 2; container `create` events without that label are listed, and none may be one made for an app ahead of its deploy |
| Image present before every repetition | step 1 |
| Load below 8 at the start of each counted part | `quiet on`, then the script waits (30 s steps, 30 minutes at most) before the warm-ups and again before the 70 counted repetitions |
| Control | p95 of the 210 samples of 1.2.3 is above 1.000 s |
| Whole check under 45 minutes | from the start of the first part to the end of the second part's teardown, cluster setup included |

Evidence recorded: product and check commits, binary SHA-256, `uptime` at the start and end of each
part, both sets of 210 samples, the script, its log, the Docker events and the daemons' journals.

The pull recorder is checked after each counted part: `docker pull` of the present image on each machine
must appear in the recorded events, after the counted window.

Second run: before each counted part, no `cargo`, `rustc` or `sccache` compile job runs on the host and no container of this run other than this check's exists (`docker ps` shows no name starting with `nca-u`, `nca-tf` or `nca-st`); the 1-minute load is below 8.

Third run: the conditions of the second run hold again (no compile job on the host, no container of this run other than this check's, load below 8 before each counted part); the build under test is `start/tail` at `da12b62c`.
