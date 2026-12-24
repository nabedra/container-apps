# COR-019: readings, expectations and definitions, fixed before the first counted run

Product: `nca-dffcb3e0` (release build, 1.2.3). Control: a debug build of `dffcb3e0` with `wait-for-attempt.patch`.

## Readings

| The record says | Read as | Source |
|---|---|---|
| A `Cron` with `schedule=None` started by `crons.runs.trigger()` | A `Job` without `schedule` and without `on`, started by `jobs.run(id)` | Reading table of the 1.2.2 run |
| `retries=0` | `Job(retries=0)` | |
| `machines.drain(id)`, default `timeout` 10 m | The SDK call with no `timeout` argument | |
| `nca machine leave` on machine 3 | The command run inside machine 3's container (it takes no id) | Reading settled for RES-004 |
| "Simulated cluster of 3 nodes, 10 seeds" | The live fixture with its 3 controllers (m1, m2, m4) and the worker m3. m4 is the third voter and never holds the job: the job `requires` a label that only m3 has while the first attempt is placed, and that m1 and m2 get once it runs. So "3 nodes" are m1, m2, m3, and "machine 1 or 2" is literal. No simulator | Run decision for simulated records. Not in the table |
| "10 seeds in 10 parallel processes (fits 30 min)" | 10 seeds, one fresh cluster each, in 3 lanes side by side (the laptop is shared). Every seed is kept; the wall time is longer than 30 minutes. 10 seeds and the live part need about 165 cluster minutes, more than the 60 the run asks to be told of; nothing is cut | Run decision. Not in the table |
| "Live cluster: the same once with `machines.drain`" | An eleventh cluster of the same kind, in one of the lanes | |
| "Sleeps forever" | `sh -c` with an endless `sleep` loop in `busybox:stable`. What the loop does on SIGTERM goes by the seed: `seed % 3 == 0` ignores it (SIGKILL after the 30 s of `stop_timeout`), 1 exits 143 at once, 2 exits 0 at once. The drain part ignores it. `stop_timeout` and `timeout` of the job are left at their defaults (30 s, 1 h) | Not in the table |

A seed also picks, with `random.Random("cor019-<seed>")`, the controller of the deploy, of `jobs.run`, of the reads and of
the drain call, the order in which m1 and m2 get the label, and the pause (3 to 18 s) before the command.

## Times

`t0` is the host's clock just before the command is sent. The machines are containers of one host, so their Docker events
carry the same clock.

| Name | Read from |
|---|---|
| The attempt stops | The `die` event of attempt 1's container in m3's inner Docker |
| The second attempt starts | The first `start` event of an attempt 2 container on any machine |
| Machine 3 is removed | The first reading of `GET /v3/machines` (every second) without m3 |
| 0 pods on machine 3 | The first reading of `GET /v3/machines/{m3}/pods` (every second) with no item; `docker ps -a` of m3 at the end holds no container labelled `nca.alloc` |

## What must be observed, in each of the 10 seeds and in the drain part

| Check | Expectation |
|---|---|
| `pre` | 3 voters, m3 not one of them; the run is `running` with one attempt, on m3; one pod container and one listed pod on m3; `retries` 0, no `schedule` |
| `stop` | 600 s <= attempt 1 dies - t0 <= 690 s |
| `second` | Attempt 2 starts on m1 or m2, more than 0 and at most 60 s after attempt 1 died |
| `retries` | The run is still `running`, at attempt 2; two attempts listed, the first `cancelled`, the second `running` on m1 or m2; one container started for it |
| `one_copy` | At the end one running container of the run, attempt 2, on m1 or m2 |
| `gone` | Leave: m3 is gone at most 720 s after t0. Drain: 0 pods listed on m3 at most 720 s after t0 |
| `gone_spec` | The same against 690 s (SPEC: drain timeout + 30 s + 60 s of the command; the pass criteria say 12 m). Reported beside `gone`, not required by the script |
| `m3_empty` | No container labelled `nca.alloc` on m3 at the end |
| `leave_cli` | Leave only: `nca machine leave` exits 0 |
| `drain_done` | Drain only: the drain read says `completed` and m3 is `draining` |
| `drain_call` | Drain only: whether `machines.drain()` returns or raises is recorded. Reported, not required by the script: the pass criteria speak of the pods, not of the call |

## Negative control

One seed (0, leave) on a cluster of the mutant, `drain_pass` of which never reaches the limit after which it stops an
attempt. Expected: at 720 s m3 is still listed, `leaving`, with its pod; `stop`, `second` and `gone` fail.

## Load

A case starts when the 1-minute load is below 12 (at most 30 minutes of waiting, then it starts anyway and says so).
The record's times are in minutes. The load is recorded at the start and end of every case and beside every time.

## Retries

A `503` that names no leader is sent again for up to 30 s, counted and listed.
