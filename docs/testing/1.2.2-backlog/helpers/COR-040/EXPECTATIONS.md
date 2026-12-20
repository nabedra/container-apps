# COR-040 expectations (written and committed before the counted run)

Binary `~/nca123/rel/nca-468cc045` (sha256 starts `d64b67a9`), by path. API v3, `X-NCA-API-Version: 3`.

## Names (reading tables, and what they lack)

- `apps.pods(app_id)` is `GET /v3/apps/{id}/pods`; `nca app pods` is the same endpoint (`docs/api/v3.md`, Command line). The state is
  `Pod.state` in v3 (`Pod.status` in v2: "Pod and machine lifecycle use `state`"). v3.md does not list the values again; the list and
  the meaning of each are those of `docs/api/v2.md` section 9 ("Pod.status"), which v3.md keeps for what it does not restate. Nine
  names: `pending pulling starting running ready draining stopped failed unknown`. `Pod.ready` is true exactly when the state is `ready`.
  Code that makes the names: `status_name` in `daemon/src/state/rollout.rs` and `pod_status` in `daemon/src/api/v2/apps_read.rs`.
- A cron run's pod is a job run's pod: `Pod.kind` is dropped, a job pod has `job_id` and `run_id`. `apps.pods` does not list it;
  `GET /v3/machines/{id}/pods` does (v2.md: "`machines.pods` lists it, `apps.pods` does not", kept). The record's "`running` in place
  of `ready`" is read as: a run's pod never reads `ready` and its `ready` flag is false.
- "Scale to 0" is a deploy of the same app with `scale=0` (`cluster.deploy`). `apps.stop` is a different act (v2.md: pods of a stopped
  app read `stopped` from the stop until the machine confirms the container removed); the seeded rounds use it in about a quarter of
  the cases as the last step.
- "An app with a tag that does not exist shows `failed`": v3.md ("Validation errors") says the unknown tag is `400 invalid` at the
  image "before anything is committed". The deploy is refused, so no app and no pod exist to show `failed`. The tables do not cover
  this sentence. It is read as: the deploy is refused with `ValidationError` naming `resources[0].image`, and nothing is left (round
  `f1`). The documented `failed` (v2.md: "The container exited, crashed or could not be created ... `message` has the reason";
  "`failed` means the last pull or start attempt failed") is observed instead on three pods that fail for real: a pull whose layer
  is missing from the registry (`fpull`), a command that does not exist (`fstart`), a process that exits with code 3 (`fcrash`).
  That is a substitution, and the note says so.
- `failed` and `unknown` are outside the sequence `pending pulling starting running ready draining stopped`. They are taken out of a
  pod's sequence before the order is judged, and in the failure rounds the pod is judged up to its first `failed` (the retry after a
  failure is not part of one attempt's sequence; any state after it is listed, not judged).

## The order rule (all checks)

For one observer and one pod id (a pod id that disappears and a new pod id in the same slot are two pods), the sequence of states
(consecutive repeats collapsed) has no step to an earlier state in `pending pulling starting running ready draining stopped`,
except `ready` to `running`. `starting` after `running` or `ready` is allowed only after a container restart; no round restarts a
container, so it is not allowed. An unnamed state is a failure. Pod.ready must equal (state == ready) at every reading.
Each observer is judged alone (leader controller, follower controller, `nca app pods` through a third controller).

## What is documented for each state (v2.md section 9)

- `pending`: wanted, no machine yet (placeholder pod id `<app>:<slot>:pending`, `machine_id` null), or placed and waiting.
  A placed pod has a new id (`<app>:<slot>:<allocation>`): the placeholder and the placed pod are two pods.
- `pulling` only while the machine pulls the image. A machine that holds the image does not pull. `starting`: the container is
  created and started. `running`: container up, readiness not passing. `ready`: readiness passes.
- `draining`: retired (scale-down, rollout, restart, drain): "its container gets SIGTERM once every reachable machine has dropped it,
  at most 5 s after the retirement, and SIGKILL 30 s after SIGTERM. Listed until its machine confirms the container removed."
- `stopped`: pod of a stopped app, from the stop until the machine confirms the container removed; then it is no longer listed.
- `unknown`: "Every other placed pod of a machine committed `unreachable` ... reads `unknown` with `ready: false` and `message`
  `machine <id> is unreachable` ... from that commit until the machine is reachable again, when it reads its real status."
  So the documented return is: back to the state it really has (`ready`, or `running` while its readiness is checked again). The
  record allows no other backward step, and a return to `pending`, `pulling` or `starting` of the same pod id would break it.
  Written down before the run: if the leader replaces the pod while the machine is away, the old id leaves the list and the new
  pod is another pod in the same slot; then the return of the old id is not observed, and that is reported as not observed.

## Rounds and what each must show

Round `canon`: 3 pods, `reserved_cpu` 0.1, image absent from every machine (6 MiB random layer, pushed to the fixture registry whose
egress is limited to 24 Mbit/s with `tc tbf`, so a pull lasts about 2 s or more), `health` `/health` that passes 10 s after the
process starts, SIGTERM exits 5 s later; deploy, wait for 3 ready, one deploy with `scale=0`, wait until the list is empty.
- Each of the three observers: each pod's sequence has no backward step (the order rule); `pulling`, `running` and `draining` each
  seen at least once among the pods. Required for the two raw observers (200 ms). For `nca app pods` (2 s) the same is reported and
  counted as required only when the raw observers need it; a miss is reported as `info`.
- Three placed pods. `running` lasts 9 to 25 s per pod (first `running` reading to first `ready` reading): the process answers
  `/health` 10 s after it starts and the machine's probe sees it within its interval.
- Draining listing 4.5 to 20 s (term 5; see below).

Seeded rounds (seed 1..50, `rounds.plan(seed)`): pods 1 to 4, time to readiness 0/1/2/3/4/6/8 s, stop time (SIGTERM to exit)
0/1/2/3/5 s, image cached on every machine (docker pull on all four before the deploy) or absent, a job run beside the app
(run_for 2/3/4/6 s, started 0 to 4 s after the deploy), a scale-down to 0..n-1 pods 0.3 to 4 s after the deploy (while pods still
start), and as the last step either a deploy with `scale=0` or `apps.stop`. Up to 5 rounds at once, as many seeds as fit in 45
minutes of rounds (at least 20 of 50). Per round and observer:
- order rule, names, ready flag: required for all three observers.
- cached image: no pod ever shows `pulling` (required, all observers).
- absent image: on each machine that ran a pod which became ready, at least one pod of it shows `pulling` (required for the raw
  observers; the lower-rate observer reported).
- time to readiness 2 s or more: each pod that became ready shows `running` first (required for the raw observers).
- stop time 2 s or more, or an ignored SIGTERM: each pod that became ready shows `draining` or `stopped` (required, raw observers).
- a pod that became ready and was retired stays listed as `draining`/`stopped` at least (stop time - 0.5) s and at most
  5 + stop time + 10 s from the first such reading to the first reading without it (raw observers). With `TERM_DELAY=ignore`
  (round `ignore`, default stop timeout): 29 to 40 s ("until its process exits or the 30 s stop deadline passes"; SIGTERM at most 5 s
  after the retirement and SIGKILL 30 s later; the lower bound allows SIGTERM at once).
- the leader's list is empty within 5 + stop time + 10 s of the last scale-to-0 or stop (40 s with the ignored SIGTERM).
- the round converges: the leader lists the target number of pods all `ready`, within 150 s.
- job run: the pod(s) of the run in the machines' lists (leader and follower observer): order rule, never `ready`, `ready` flag
  false, only states of the documented set, `running` shown when `run_for` is 3 s or more; the run ends `succeeded`.
- polling: median gap between two readings of a raw observer at most 0.30 s (the other numbers, p99 and gaps over 0.5 s, are reported).
- no timeout, no harness exception, apps and jobs removed.

Failure rounds: `fpull` (the largest layer is deleted from the registry's storage after the push; the manifest stays), `fstart`
(`command ["/nonexistent"]`), `fcrash` (`sh -c "sleep 2; exit 3"`, 2 pods). Required (raw observers): `failed` observed; the order rule
up to the first `failed`; the reason in `message` contains `pull` (fpull), `start` (fstart), `code 3` (fcrash); `pulling` before
`failed` (fpull), `starting` before it (fstart), `running` before it (fcrash).
Round `f1`: deploy of `<registry>/live/<name>:nope` raises `ValidationError` whose text names the image; afterwards `GET /v3/apps/c40f1`
and `/pods` answer 404 and the app is not listed.

Round `unknown` (alone on the cluster, after the others): 4 pods on 4 machines, pause the container of worker `m3`
(`docker pause`), poll until a pod reads `unknown` (150 s at most), 20 s more, `docker unpause`, wait for 4 ready (120 s). Required:
`unknown` observed by both raw observers, with `ready` false and the message `machine <id> is unreachable`; the order rule for every pod id
with `unknown` taken out; 4 ready pods after the resume. Reported, not judged: the time from the pause to `unknown`, what the pod
read before and after, whether its id returns or a new pod takes the slot.

## Control (negative)

`helpers/COR-040/ready-then-starting.patch` (`daemon/src/api/v2/apps_read.rs`, `pod_status`): a pod that has been `ready` for more than 3 s
reads `starting` (`ready` stays true). Built from `468cc045` with `~/nca123/bin/mutant`. The same `rounds.py` and `check.py`
(phase A and seeds 1 to 5) must fail the order rule on every observer for every pod that stays ready more than 3 s (`ready` to
`starting`), and the ready-flag rule. The run on the product must show neither.

## Not covered (decided now)

- No container restart round (the `starting` after a restart that the record allows is not exercised).
- No `apps.stop` of the canonical round; `stopped` is reached only by the seeded rounds that end with `apps.stop`.
- `unknown` is taken from a paused worker only; no network cut, no controller.
- A pull failure is a missing layer, not an unreachable registry.
- The simulated cluster (3 nodes, 50 seeds) is replaced by seeded rounds on the live cluster, as the task allows; the number of
  seeds that ran is reported.

## Changes after the rehearsal (before the counted run; no expectation was loosened)

A rehearsal (phases A to C on the throwaway seeds 1 to 9, output not used) found two faults of the harness.
- `image/app.sh`: a SIGTERM trap that runs the builtin `sleep` ended early when a background job of the same shell exited (the
  builtin runs inside the shell and a SIGCHLD cuts it short), so a process meant to exit 5 s after SIGTERM exited within 1 s. The
  handler now calls `/bin/sleep` and the main loop is a plain `sleep 0.2` loop. The expectations (exit `TERM_DELAY` after SIGTERM)
  are unchanged. Checked by hand with `docker stop` on a machine before the run: 5 s delay, stop took 6.5 and 7.6 s under a laptop
  load of 30.
- `check.py`: the rule "pulling on each machine that ran a ready pod" took only the ready pods of the machine into account; the
  written text says "at least one pod of it" (the machine), so every pod placed on that machine counts. A pod can be replaced after
  a long pull and the replacement finds the image present.
