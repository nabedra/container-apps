# VZERO-001 on the commit that ships: a request to an app with zero pods starts one pod and is served by it

2026-12-23, on GitHub runners (Ubuntu 26.04, kernel 7.0.0-1024-azure, 4 CPUs, Docker 29.4.2). Nothing ran
on the laptop.

- Product: `release/1.2.5` at `982a4fc9` (F). In both runs no file of `daemon`, `sdk`, `scripts` or
  `aws-handler` differed from it.
- Binary, built by `record.yml`: `nca 1.2.5`, SHA-256
  `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, the shipping build.
- Check: the committed check of 1.2.2 (`scripts/live/vzero.py`, `vzero.sh`), copied to
  [helpers/VZERO-001/final](../../helpers/VZERO-001/final/EXPECTED.md), expectations committed first.
- Run 1, the whole check with its control: https://github.com/nabedra/container-apps/actions/runs/51311412133
  (commit `f3f8e685`, 10:50 to 11:09 UTC, 31 observations: 24 pass, 6 info, 1 fail; load 1.24 at the start,
  0.96 at the end).
- Run 2, the one rerun of the failed step, for a fault of the harness:
  https://github.com/nabedra/container-apps/actions/runs/51318199882 (commit `7265f098`, 11:29 to 11:31 UTC,
  5 observations: 4 pass, 1 info).
- Machines: three containers with systemd and their own Docker (2 CPUs, 3 GiB): `m1` controller with
  ingress, `m2` worker with ingress, `m3` worker; `python:3.11-alpine` in all three. Confirmed by
  `nca machines` in both runs.

## Changes to the committed check

| Change | Why |
|---|---|
| Copied here; paths to `scripts/live/` adjusted | The place |
| `FORWARD` set to `DROP` on every machine before `nca setup` (it was `ACCEPT`); still `DROP` at the end | F gives a pod its network itself. Harder than the committed setup |
| `runner.sh` records runner, commit and binary, and samples each pod's CPU cap and throttling from the machine's side | The place; `FINAL-NOTES.md` |
| Run 2 only: `--only-ready`, and the step waits until `apps.pods` is empty or has one ready pod | The harness fault below |

`vzero.sh` already used `nca setup` and `nca join`. No expectation, bound or count changed.

## The harness fault

In run 1 "50 requests with one ready pod: no wake call" failed on its own precondition: `ready pod before:
False ([('vzweb:0:144', 'draining', False)])`. The app had gone to sleep 13 s earlier (no request for the
cooldown), the test server ignores `SIGTERM`, so its pod stayed listed for its `stop_timeout` of 30 s. The
committed step wakes the app only when `apps.pods` is empty. All 50 requests answered `200`; the one new
`wake call` line was for the first, sent while no pod was ready. The steps before are quicker on F than in
1.2.2 (a wake took 6 to 12 s then, 0.6 s now), so the step now met this race.

## Tester's reading

| Sentence of `pass_criteria` | Observed | Run | 1.2.2 saw |
|---|---|---|---|
| Deploy the app and see one pod | true: deploy exit 0, one ready pod on `m1` | 1 | same |
| then let it reach zero pods | true: none listed 64.1 s after the start of the deploy | 1 | 64.2 s |
| `GET` through `m1` from zero pods: `200`, same method, path, header, body SHA-256; one pod | true: `200` in 0.60 s | 1 | 6.06 s |
| `POST` with 1 MiB through `m1` | true: `200` in 0.61 s, 1,048,576 bytes, SHA-256 equal; one pod | 1 | 12.04 s |
| `GET` through `m2` | true: `200` in 0.58 s | 1 | 6.54 s |
| `POST` with 1 MiB through `m2` | true: `200` in 0.69 s | 1 | 12.03 s |
| (it sleeps again after each) | zero pods 77.6, 67.0, 77.1 and 79.1 s after the response | 1 | 62.8 to 70.9 s |
| 20 requests at once: all `200`, never more than one pod | true: 20 of 20 `200` and intact, slowest 0.65 s; 35 samples every 0.1 s, counts `[1]`, one pod ID; pod on `m1` | 1 | 5.91 and 9.82 s |
| Stopped app: `503`, no pod within 30 s | true: `503 app is stopped` in 0.00 s (`m1`) and 0.01 s (`m2`); 88 samples over 45 s, all 0 pods | 1 | same |
| App whose `max_runtime` expired | true: `503 app is stopped` in 0.00 s on both; 89 samples, all 0 | 1 | same |
| App with `scale=0` | true: `503 no ready upstream` in 0.50 s on both; 89 samples, all 0 | 1 | at once |
| Pod never ready: `503`, `Retry-After: 5`, 30 to 40 s | true: `503 app is starting`, `Retry-After: 5`, 30.01 s | 1 | 30.01 s |
| One ready pod, 50 requests: no wake call | true: ready pod before; 50 of 50 `200`; `wake call` lines `m1` 1 to 1, `m2` 0 to 0 | 2 | pass |
| after stopping the ingress daemon the route still answers `200` | true: daemon on `m2` `inactive`, 6 of 6 `200` | 2 (and 1) | pass |
| `Autoscale(min=0)` without route or external total rule: `invalid` at `scale.min` | true: `invalid`, path `resources[0].scale.min` | 1 | same |
| An app that `connects_to` it: `invalid` | true: `invalid`, path `resources[0].connects_to` | 1 | same |
| Redeploy the sleeping app with a changed variable: one pod with the new value | true: `sleeping` before; exit 0 in 1.0 s; one ready pod, generation 2; it answers `two` | 1 | same, 7.1 s |
| Control: `min=1`, one ready pod, first request answered with no wake call | true: `200` through `m1` and `m2`; `wake call` lines 17 to 17 and 15 to 15 | 1 | same |

The control's instrument counts wake calls: the same journals gained lines at each request from zero pods.

## Found beside the pass criteria: a wake waits for the old pod to stop

A request that arrives after an app has gone to sleep, while its last pod is still stopping, is held until
that pod is gone. Only then does the new pod start.

| Request | Sent after the scale to zero | Answer |
|---|---|---|
| Run 1, `GET /ready/0` through `m1` | 13 s | `200` after 17.62 s (`waited_ms=17612`) |
| Run 2, `GET /during-drain` through `m1` (the diagnosis) | 0.3 s | `503`, `Retry-After: 5`, `app is starting` after 30.01 s; `outcome="not ready in time" wake="started"` |

In run 2 `apps.pods` listed the old pod `draining` until 11:30:48.956 and the new one at 11:30:49.460, after
the `503`. A wake with no old pod took 0.6 s.

- Where (read in the code): `daemon/src/scheduler/model.rs:321-324`, `alloc_generation` places no copy of a
  slot while a row of the current generation is on a kept machine, a stopping one included.
  `daemon/src/state/wake.rs:83` has by then set the count to 1 and answered `Started`. The wake waits
  30 s (`daemon/src/machine/wake.rs:36`), the same as the SDK's default `stop_timeout`.
- What a user sees: an app whose process does not exit on `SIGTERM` answers the first request after it goes
  to sleep late, or with `503` if the request comes right at the start of the stop. A later request is
  served. With a longer `stop_timeout` the window is longer (not tried).
- The texts: the record's specification says "A request to one of its routes while it has zero pods starts
  one pod and is answered by that pod", and "If the pod is not ready within 30 seconds the answer is `503`".
  `apps.pods` still lists the stopping pod, so whether the app "has zero pods" then is open. No sentence of
  `pass_criteria` covers this case.
- Not new in F: the same line is at `573ac3c5` (1.2.4), read and not run.

## Also seen

- Run 1, `WARN` lines on `m1`: two `could not set the CPU limit` (`container is marked for removal`) and four
  `pod interface guard incomplete` (`container ... is not running`), at moments a pod was being removed. Run
  2, one on `m2` right after the join: `the machine does not answer over the overlay`. No panic.
- CPU caps: `vzweb`, `vzmin1` and the other small apps 0.1 core once ready, throttled in at most 1 period
  per container; `vzcpu` 1 core, 32 of 707 periods. `vzslow`, never ready, had no cap, within its 300 s
  startup time (`docs/api/v3.md`: the cap holds from ready, at the latest from the end of the startup time).
- The committed script also ran the observations of VZERO-002 (not this record): 7 pass, 2 info (one is the
  simulated-cluster sentence, not observed live). Asleep 66.1 s after deploy; one pod for 19 requests over
  3 minutes; asleep 65.5 s after the last; a request held 90.7 s answered `200`; with a busy core asleep
  after 76.1 s; the `min=1` control kept one pod for 1,060 s.

## Not covered

- Every sampled pod ran on `m1`, so `m2` was always the ingress without the pod and `m1` the one with it.
- Run 2 repeated only the 50-request sentence; the rest stands on run 1.
- One runner, x86-64; no real VM. The check does not stop an app that has a fixed `scale`.

## Run it again

```bash
gh workflow run record.yml --ref final/VZERO-001 -f record=VZERO-001 -f ref=final/VZERO-001 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$RECORD_OUT"'
```

`--only-ready` after `"$RECORD_OUT"` runs the rerun alone. Raw results: [assets/VZERO-001/final](assets/VZERO-001/final/)
(`first/` is run 1, `rerun/` run 2).
