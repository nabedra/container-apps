# VZERO-001, final round: what is expected

Written and committed before the first dispatch. The check is the committed check of 1.2.2
(`scripts/live/vzero.py` with `vzero.sh`), copied here; its expectations and bounds are unchanged.
Product: `release/1.2.5` at `982a4fc9` (F), built by `.github/workflows/record.yml` on the runner. One
dispatch: the whole check once, which holds the record's control. No rerun.

## Readings

No two texts contradict each other on what this check observes.

| Text | Text | Reading |
|---|---|---|
| Record: "A stopped app, an app expired by `max_runtime` and an app with fixed `scale=0` answer `503` and start nothing." It names no time. | `docs/api/v3.md`: a stopped or expired app answers "at once"; a `scale=0` app "after half a second. A pod that this ingress loads within that time gets the request instead." | As the record words it: the status is `503` and no pod is listed. The answer time is reported, not judged. No pod can come for these apps, so the half second changes nothing the record observes |

## Changes to the committed check

| Change | Why |
|---|---|
| The copy lives here: `ROOT` is seven directories up, `lib.sh`, `lj.py`, `Dockerfile.machine` and `vzero_server.py` are read from `scripts/live/` unchanged | The place |
| Every machine's `FORWARD` policy is set to `DROP` before `nca setup` | F gives a pod its network itself; a Docker host has `DROP`. A harder setup than the committed one, never an easier one |
| `forward-at-end-m*.txt` records the policy at the end | To see what the run ran with |
| `runner.sh`: records the runner, commit and binary; samples every pod container's CPU cap and throttling every 5 s from the machine's side | The place; `FINAL-NOTES.md` asks for the cap and throttling where a committed check gives its app less than one core (`vzweb`: `reserved_cpu` 0.1, no `max_cpu`). The apps are not changed |

`vzero.sh` already used `nca setup` and `nca join`, so nothing changed for that. The check still sends
`image` as `{"ref": ...}`, which F accepts.

## Expected, sentence by sentence of `pass_criteria`

Three machine containers on the runner: `m1` controller with ingress, `m2` worker with ingress, `m3` worker;
`python:3.11-alpine` loaded into all three. Observation names are those of `results.json`.

| Sentence | Expected |
|---|---|
| Deploy the app and see one pod, then let it reach zero pods | deploy exit 0, one ready pod; then `apps.pods` lists none within 150 s of the deploy |
| `GET`, and after it sleeps again a `POST` with 1 MiB, through each ingress machine | four times from zero pods: `200` from the pod, same method, path, header and SHA-256 of the body; `apps.pods` one pod |
| From zero pods 20 requests at once | 20 of 20 `200` and intact; `apps.pods` (every 0.1 s) never more than one |
| Stopped app; expired app; `scale=0` | zero pods before; `503` through `m1` and `m2`; no pod listed during 45 s |
| A pod that never becomes ready | `503`, `Retry-After: 5`, 30.0 to 40.0 s after the request was sent |
| One ready pod, 50 requests; then the ingress daemon stopped | 50 of 50 `200`, no new `wake call` line on `m1` or `m2`; after `systemctl stop nca` on `m2` six requests through it answer `200` |
| `Autoscale(min=0)` without route; `connects_to` | refused, `invalid` at `scale.min`; refused, `invalid` at `connects_to` |
| Redeploy the sleeping app with a changed variable | zero pods before; one pod, which answers `VZ_VALUE=two` |
| Control: `min=1` with one ready pod | first request through each ingress machine `200` with no new `wake call` line |

The same `wake call` count that the control expects to stay is expected to grow in the requests from zero
pods; if it never does, the control says nothing and is reported so.

The committed script goes on to the observations of VZERO-002 on the same cluster. They run unchanged and
are reported apart; they are not part of this record.
