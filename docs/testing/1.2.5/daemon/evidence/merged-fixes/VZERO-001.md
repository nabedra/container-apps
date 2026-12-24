# VZERO-001 on the merged branch: a request to an app with zero pods starts one pod and is served by it

2026-12-24. Verdict: **PASS**. The whole check once, control included; no step rerun.

- Product: `merge/fixes-into-125` at `57356e71`; the run built `e25f0c8a`, which adds one script under `docs/`.
- Run [51471015132](https://github.com/nabedra/container-apps/actions/runs/51471015132), GitHub runner (Ubuntu 26.04.1,
  4 CPUs). Binary SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`.
- Check: the committed `helpers/VZERO-001/final/`, unchanged. It shared the runner with the VLINK-001 check (its own
  machines and subnet).

| Sentence of the pass criteria | Observed |
|---|---|
| one pod after deploy, then zero | zero 63.9 s after the start of the deploy |
| `GET` and 1 MiB `POST` through both ingress machines from zero: `200`, intact, one pod | 0.44, 0.49, 0.52, 0.78 s; asleep again 67 to 79 s later |
| 20 requests at once: all `200`, never more than one pod | 20 of 20 intact, slowest 0.52 s, count never above 1 |
| stopped, expired and `scale=0` apps: `503`, nothing starts | true, 0 pods over 88 and 89 samples |
| pod never ready: `503`, `Retry-After: 5`, 30 to 40 s | 30.00 s |
| one ready pod, 50 requests: no wake call | 50 of 50 `200`; wake lines unchanged |
| ingress daemon stopped: route still answers | 6 of 6 `200` |
| `min=0` without route or total rule, and `connects_to` it: `invalid` | true, `scale.min` and `connects_to` |
| redeploy of the sleeping app: one pod with the new value | `two`, deploy 1.0 s |
| control: `min=1`, first request with no wake call | true through both ingress machines |

Not looked at again: the earlier finding beside the criteria, that a request arriving while the last pod still stops
waits for it.

## Rerun

```bash
gh workflow run record.yml -f record=VZERO-001 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$RECORD_OUT"'
```
