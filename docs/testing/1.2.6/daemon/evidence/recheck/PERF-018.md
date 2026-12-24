# PERF-018: ingress overhead against the proxy alone

**PASS**, 2026-12-24, 1.2.6 at `fab6016a3`.

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`. Binary SHA-256 `50cff36af79e...`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 08:24 to 08:37 UTC. Three Docker machines of 4 CPUs and 4 GiB, the load
  from a fourth container with oha 1.9.0 (4 CPUs, 64 connections). Nothing else ran.
- The proxy alone, as `READINGS.md` has it (1.2.6 has no proxy image): `caddy:2.11.3`, image
  `sha256:5190456911cee510988a5fb9996188ef866fbcca3235cad19bf05f5f8f33386f`, on `m1` with host networking, after `nca` and
  its ingress were stopped.
- Each mode: 10 s warm-up, 5 runs of 30 s at the highest rate, 5 of 30 s at 2,000 requests a second.

| Sentence | Result | `nca` | Caddy alone |
|---|---|---|---|
| Route with `https=False`, 2 pods on the other two machines, 1 KiB body | PASS | pods on `m2`, `m3` | the same pods |
| Each instance serves 40% or more of every run | PASS | smallest share 0.496 | 0.497 |
| At least 5,000 requests a second with 64 connections | PASS | 9,246 median (7,108 to 9,306) | 7,902 median |
| p99 at most 10 ms at 2,000 requests a second | PASS | 0.935 ms median (0.920 to 0.985) | 1.391 ms median |
| Rate at least 0.95 times the proxy alone's | PASS | 1.170 times | |
| p99 at most 1.1 times the proxy alone's | PASS | 0.672 times | |

- No answer other than 200. The only errors are requests still under way when a 30 s run ends, which oha aborts.
- The load of the machine rose to 23 during the runs at the highest rate, from the load generator and the measured
  proxy themselves.
- The row has no negative control.
- Attempts: 1 of 2.
- Files: [run log](assets/PERF-018/check.log), [oha outputs](assets/PERF-018/oha-outputs.tar.xz), the
  [configuration of the proxy alone](assets/PERF-018/Caddyfile).

## Run it again

```bash
scripts/aws/check run PERF-018 --ref <branch>
```
