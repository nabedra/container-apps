# PYCOR-039: expectations, written before the first run

Record: app autoscaling declared through the SDK. Reading (README table, nothing else): `/v2` is `/v3` (`POST /v3/apps/{id}/metrics`,
`POST /v3/deploy`); `cpu` and `memory` of the record's pod are `reserved_cpu` and `reserved_memory`; the app is declared with
`cluster.deploy(App(...))`; `PodSpec` is flat. The table has nothing on autoscaling, so the numbers (`min=1`, `max=4`, `target=100`,
`max_age="20s"`, cooldowns `5s` and `10s`, 60 s, 3 times `max_age`, 3 minutes) are the record's, unchanged.

## What v3.md and the daemon say today (names mapped before the run)

`docs/api/v3.md` has little: line 36 (an `Autoscale` `scale` with `min` 0 needs a route or an external total rule), lines 375-401 (sleep and
wake), line 79 (the `timestamp` of a custom value is the time of its push, the cluster's receive time when it gave none). Everything else
about autoscaling is v2.md, which v3.md leaves in force ("retain the previous methods"): section 7.1 (`Autoscale` defaults: `min 1`,
`rules [cpu 70]` stored explicitly, `scale_up_cooldown 30000`, `scale_down_cooldown 300000`, custom rule defaults, `max_age` in ms),
section 8 (an `Autoscale` policy change does not restart pods; the autoscaled current count is excluded from the equality that makes a
redeploy `unchanged`), section 11 (`POST /v2/apps/{id}/metrics`: `name`, `value`, `pod_id`, `timestamp`). The daemon (commit `99c364ed`):

| Name in the record | Reading |
|---|---|
| `Autoscale(min, max, rules, scale_up_cooldown, scale_down_cooldown)` | `scale` of the app; wire `{min, max, rules, scale_up_cooldown, scale_down_cooldown}` in ms (`sdk specs.py Autoscale.to_dict`) |
| `Metric.custom("queue_depth", target=100, source="external", max_age="20s")` | rule `{type custom, name, target, aggregation total (default), source external, max_age 20000}`; `aggregation` defaults to `"total"` |
| default rules | `[{type cpu, target 70}]`, written into the declaration by the SDK and stored by the daemon |
| `AppStatus.desired_pods` | the autoscaled count of a running app (v2.md section 9); `ready_pods` the ready ones |
| count formula | total rule: `ceil(value / target)` (`scaling/mod.rs:419` `ceil_count`, `:537`), clamped to `[min, max]` (`:566` `decide`) |
| stale sample | a custom sample older than the rule's `max_age` makes the rule "not valid for a scale-down": the count may rise on other rules but never falls (`scaling/mod.rs:493-494`, `:577-592`) |
| `max_age` missing from the declaration | not refused: the daemon fills **60 000 ms** (`v2/validate/app.rs:227` `DEFAULT_MAX_AGE_MS`, used at `:341`, stored explicitly at `:371`; `state/deploy.rs:1581-1583`) |
| autoscale interval | 15 s by default (`lib.rs:473`); cooldowns are checked at each tick, so both record cooldowns (5 s, 10 s) are shorter than the interval and cannot be told apart from it in a timeline |
| identical redeploy | action `unchanged`, count kept (`state/deploy.rs` no-op detection; v2.md section 8, point 8) |
| changed policy | count kept, clamped to the new bounds (`state/deploy.rs:1601-1609` `replicas`: `current.clamp(min, max)`), no pod restart (v2.md section 8) |
| push validation | name `^[A-Za-z_][A-Za-z0-9_:]{0,127}$`, value finite, `timestamp` integer ms, at most 60 s ahead of the cluster clock, `pod_id` a pod of the app; a push with an older `timestamp` than the stored sample of the same (app, name, pod) is ignored, a newer or equal one replaces it (`scaling/api.rs:119-141`, `scaling/mod.rs:209-215`) |

## What the daemon does without `max_age`, and what that means for the control (stated before the run)

The control drops `max_age` from `Metric.to_dict()`. The daemon does not refuse that: it uses a default of 60 s. So the control does not
make every sample fresh forever; it makes a sample fresh for 60 s instead of 20 s. Consequences, fixed now:

* The record's sentence "after the pushes stop, the count does not fall below its last value for 3 times `max_age`" (60 s) is **not
  separated** by the control. In the control the last sample (250, which recommends 3) stays fresh for 60 s and recommends the count it
  already has; after 60 s it is stale and holds. The count does not fall in either build. I check the sentence as written (K4) and expect the
  control to **pass** it. I report that, and do not change the control.
* "A sample older than `max_age` never causes a scale-down" is separated by pushing a sample whose `timestamp` is 35 s in the past (K5).
  Product, `max_age` 20 s: the sample is stale at every tick, the count holds. Control, default 60 s: at the first tick after the push
  (within 15 s) the sample is 35 to 50 s old and fresh, it says 0 (clamped to `min` 1), and the count falls to 1 (the cooldown is long
  over). K5 is an addition to the record's text, made to reach its last sentence ("lets stale samples scale down and fails"); it is
  written here, before the run, and run on the product and on the control alike.
* The declaration read back from the daemon shows `max_age` 20000 in the product and 60000 in the control (K1).

## Scripted part (`endpoint.py`, test CA, 127.0.0.1, no daemon)

S1, valid pushes (every combination below, each one call): exactly one request after the handshake, `POST /v3/apps/asq/metrics`; the JSON
body has exactly the keys `name`, `value`, `pod_id`, `timestamp`; `name` equal to the argument; `value` a JSON number equal to
`float(argument)`; `pod_id` equal to the argument, `null` when not given; `timestamp` a JSON **integer** (the raw bytes have digits only after
`"timestamp":`, no `.`, no exponent) equal to the aware datetime's Unix milliseconds computed independently as
`(dt - datetime(1970,1,1,tzinfo=utc)) // timedelta(milliseconds=1)` (a floor: 999 microseconds give 0 ms), `null` when not given. Cases: 7
datetimes (UTC with 123456 us, UTC with 999 us, +05:30, -08:00, the epoch, year 2100, `Europe/Madrid` when tzdata exists), crossed with
`pod_id` `None` and `"asq:0:17"`; names `queue_depth`, `q:x_1`, `_a`, a 128 character name; values `250`, `10000`, `0`, `0.5`, `-3.25`, `1e15`; with and
without `timestamp`. All must pass (required).

S2, naive: `timestamp=` a naive `datetime` (`datetime(2026,12,16,12,0,0)`, `datetime.now()`, the UTC time with `tzinfo` removed, and an aware-looking
`datetime` whose `tzinfo.utcoffset()` returns `None`) raises exactly `ValidationError`, the endpoint log stays empty (0 requests, 0 connections)
for all of them (required). Not demanded by the record, only recorded: a `timestamp` that is not a datetime (an int, a string, a float, a `date`)
raises `ValidationError` with 0 requests too (information; expected from `_common.py timestamp_ms`).

S3, declaration: `cluster.deploy(App(... scale=Autoscale(min=1, max=4, rules=[Metric.custom("queue_depth", target=100, source="external",
max_age="20s")], scale_up_cooldown="5s", scale_down_cooldown="10s")))` sends one `POST /v3/deploy` whose app `spec["scale"]` equals
`{"min": 1, "max": 4, "rules": [{"type": "custom", "name": "queue_depth", "target": 100, "aggregation": "total", "source": "external",
"max_age": 20000}], "scale_up_cooldown": 5000, "scale_down_cooldown": 10000}` and whose raw bytes hold `"max_age":20000`, `"scale_up_cooldown":5000`,
`"scale_down_cooldown":10000` as integers. `Autoscale(min=1, max=4)` sends `{"min": 1, "max": 4, "rules": [{"type": "cpu", "target": 70}],
"scale_up_cooldown": 30000, "scale_down_cooldown": 300000}` (the default rules are sent, not left out) (required).

## Live part (3 controllers m1, m2, m4 with a worker m3 on `nca-99c364ed`, SDK of this clone, Python 3.14)

Client A (m1) pushes, client B (m2) deploys, client C (m4) reads. App `asq`: busybox from the fixture registry, `port=None`,
`reserved_cpu=0.05`, `max_cpu=0.1`, `reserved_memory=16Mi`, `max_memory=32Mi`, a sleeping loop, the record's `Autoscale`. A thread reads
`apps.status("asq")` once a second through C for the whole run (the timeline: `desired_pods`, `ready_pods`, `running_pods`, `state`, `generation`,
`revision`, the host's one-minute load) and a pusher thread pushes the current value every 5 s through A (a sample is never older than 5 s plus
the call, under `max_age`), with an immediate push when the value changes. Times are seconds from the start of the script; "within N s of
a phase" is measured from the start of the first push call of the phase to the end of the poll that first shows the state.

K1. Deploy: action `created`; ready within 240 s; `desired_pods` 1 and `ready_pods` 1 with no sample pushed; the declaration read back by
`apps.get("asq").to_dict()["scale"]` equals the one sent (S3), `max_age` 20000.
K2. Push 250: within 60 s `desired_pods` 3 and `ready_pods` 3.
K3. Push 10000 (the clamp): within 60 s `desired_pods` 4 and `ready_pods` 4; over the whole timeline `desired_pods` stays in [1, 4] and `ready_pods` never exceeds 4.
K3b. Push 0: within 60 s `desired_pods` 1 and `ready_pods` 1; the count falls at least 10 s (`scale_down_cooldown`, minus 1 s of polling
slack) after the previous change of the count. Every autoscaler-made rise follows the previous change by at least 5 s minus 1 s, every
fall by at least 10 s minus 1 s (the interval of 15 s makes both trivial; reported, not a separate sentence).
K4. After the pushes stop (the last push of a ramp to 3 pods, then 15 more seconds of pushes, then none): the count at the last push is 3;
from the end of the last push for 60 s (3 times `max_age`), `desired_pods` stays at least 3 and `ready_pods` at least 3 on every poll; read on to 90 s and reported.
K5. (Addition, see above.) With the count at 3 and no fresh sample: one push of 0 with an aware `timestamp` 35 s in the past is accepted and is
visible in `apps.metrics("asq").custom["queue_depth"] == 0.0` through C (within 10 s); for 60 s after the push `desired_pods` stays 3 and
`ready_pods` at least 3 on every poll. K5b: pushing 0 with no timestamp then gives `desired_pods` 1 and `ready_pods` 1 within 60 s (a fresh 0
does scale down, so the hold of K5 is the age, not something else).
K6. Push 350 (recommends 4, not clamped): `desired_pods` 4 and `ready_pods` 4 within 60 s. B deploys the identical declaration: action
`unchanged`; for 45 s `desired_pods` 4, `ready_pods` 4, state `ready`, the same revision and generation, and the pod ids of `apps.pods` (read every
2 s) equal the ids before; the declaration read back is equal.
K6b. B deploys the policy with `max=6` and `scale_down_cooldown="20s"` (still at 350): action `updated`; for 45 s `desired_pods` 4, `ready_pods` 4,
the same pod ids as before (no pod restarted, the count is not reset to `min`).
K7. B deploys the policy with `max=2` while at 4: within 60 s `desired_pods` 2 and `ready_pods` 2; then for 30 s `desired_pods` 2 on every poll
(the pushes still recommend 4, clamped to 2) and `ready_pods` 2.
K8. Default rules: app `asc`, `Autoscale(min=1, max=4)` (rules left out), `reserved_cpu=0.1`, no `max_cpu` (so the busy loop is held to 0.1 core by its cgroup,
whatever the laptop does), command a busy loop `while :; do :; done`: the declaration read back has the rules `[{"type": "cpu", "target": 70}]`;
within 180 s of the deploy call `desired_pods` is above 1 and `ready_pods` is above 1. The laptop is shared: the one-minute load average is
written beside every poll, and the `cpu_usage` of the pods every 3 s.

Whole run: `desired_pods` stays within [1, 4] for `asq` and [1, 4] for `asc` on every poll.

Control (`mut-PYCOR-039`, a copy of `sdk/python/src` whose `Metric.to_dict` leaves out `max_age`): the same script, `asc` left out (the
CPU rule has no `max_age`). Predicted before the run: S3 fails, S1 and S2 pass; live K1 fails on the read-back (60000), K5 fails (the count
falls to 1), K4 passes (the daemon default is 60 s), the rest passes. Whatever happens is reported as observed.

Reruns: a part that fails for a fault of the harness is run once more and both runs are kept. Nothing else is rerun.
