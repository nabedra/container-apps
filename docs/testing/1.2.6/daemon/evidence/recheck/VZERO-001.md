# VZERO-001: a request to an app with zero pods starts one pod and is served by it

**PASS**, 2026-12-24, 1.2.6 at `fab6016a3`.

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 08:25 to 08:44 UTC. Three Docker machines, two of them ingress, one of
  those a worker.
- As `READINGS.md` has it: "the ingress daemon is stopped" means the `nca` daemon of the ingress machine is stopped
  while the ingress process goes on, and a wake call is the daemon's `wake call` line.

| Sentence | Result | Numbers |
|---|---|---|
| Deploy: one pod, then zero pods | PASS | zero pods 62.0 s after the deploy started |
| `GET` and 1 MiB `POST` from zero pods through each ingress machine: 200, the same method, path, header and body, one pod | PASS | 4 of 4 intact, 0.41 to 0.44 s |
| 20 requests at once from zero pods: all 200, never more than one pod | PASS | 20 of 20; slowest 0.44 s; 33 samples, one pod at most |
| Stopped app: 503, no pod within 30 s | PASS | 503; 0 pods in 88 samples |
| App past `max_runtime`: the same | PASS | 503; 0 pods in 88 samples |
| App with `scale=0`: the same | PASS | 503; 0 pods in 88 samples |
| Pod never ready: 503 with `Retry-After: 5` between 30 and 40 s | PASS | 30.00 s |
| 50 requests with one ready pod: no wake call | PASS | 50 of 50 answered 200; 8 and 6 wake lines before and after |
| Route answers while the ingress daemon is stopped | PASS | 6 of 6 answered 200 over 10 s |
| `Autoscale(min=0)` with no route and no external total rule is `invalid` | PASS | at `scale.min` |
| `connects_to` naming a request-woken app is `invalid` | PASS | |
| Redeploy of the sleeping app: one pod with the new value | PASS | |
| Control: first request to a `min=1` app with a ready pod, no wake call | PASS (as it should) | 200, wake lines unchanged |

- The check takes its times from Python, not from `date`.
- Attempts: 1 of 2.
- Files: [verdict lines](assets/VZERO-001/verdicts.txt), [results](assets/VZERO-001/results.json).

## Run it again

```bash
scripts/aws/check run VZERO-001 --ref <branch>
```
