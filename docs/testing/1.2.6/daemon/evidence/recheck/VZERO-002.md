# VZERO-002: a request-woken app stops its last pod only after a quiet cooldown

**PASS**, 2026-12-24, 1.2.6 at `fab6016a3`.

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 08:25 to 08:51 UTC. The three machines of VZERO-001, cooldown 30 s.

| Sentence | Result | Numbers |
|---|---|---|
| Deploy, no request: zero pods after 30 to 120 s, status says sleeping | PASS | 67.3 s after the deploy started |
| One request every 10 s for 3 minutes: exactly one pod throughout | PASS | 19 requests, all 200; 180 samples, one pod in each |
| Requests stop: zero pods within 120 s | PASS | 65.0 s |
| A request held open for 90 s: the pod is not stopped, the answer is 200 | PASS | 200 after 90.4 s; 90 samples, one pod |
| One CPU core busy, no request: zero pods within 120 s | PASS | 68.2 s; CPU use 1.003 cores |
| Simulated cluster, one of two ingress machines sends no sample: one pod for three cooldowns, then zero when samples resume | PASS | the product's test `silent_ingress_machine`; zero 370 ms after they resumed |
| Control: an app with `min=1` and the same cooldown keeps one pod | PASS (as it should) | 495 samples over 990 s, one pod in each |

- The check takes its times from Python, not from `date`.
- Attempts: 1 of 2.
- Files: [verdict lines](assets/VZERO-002/verdicts.txt), [results](assets/VZERO-002/results.json),
  [the simulated cluster's log](assets/VZERO-002/simulated.log).

## Run it again

```bash
scripts/aws/check run VZERO-002 --ref <branch>
```
