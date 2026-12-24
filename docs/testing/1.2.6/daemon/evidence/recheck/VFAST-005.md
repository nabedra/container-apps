# VFAST-005: a ready pod gets traffic at once, on every machine

**PASS**, 2026-12-24, 1.2.6 at `fab6016a3`.

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`. Binary SHA-256 `50cff36af79e...`,
  36,961,552 bytes.
- Machine: AWS m7i.xlarge (4 CPUs, 15 GB), 08:25 to 08:41 UTC. Three Docker machines, ingress on `m1`. Load 1.3 at the
  start of the first part.
- It runs on 4 CPUs on purpose (`helpers/shared-older/READINGS-older.md`): on 8 CPUs the 1.2.4 control stayed within
  the bound in an earlier trial, so the check could not have told the two apart.

| Sentence | Result | Numbers |
|---|---|---|
| Ready on `m2` or `m3`, first 200 through `m1` at most 0.3 s later for 95% of 40 | PASS | p95 12.0 ms (min 7.4, p50 9.5, max 16.1); 200 in 40 of 40 |
| A pod that stops being ready gets no request more than 0.3 s after the event, in 19 of 20 | PASS | 20 of 20; max 6.9 ms (min -13.2, p50 -2.9, p95 4.2) |
| Control: `release/1.2.4` at `573ac3c5` has a p95 above 0.3 s in the first part | PASS (it failed as it should) | p95 1,121.8 ms (min 115.1, p50 151.9, max 1,152.8); 3 of 40 over |

- In all 40 repetitions the pod ran on `m2`.
- The check takes its times from Python, not from `date`.
- Attempts: 1 of 2.
- Files: [verdict and summary lines](assets/VFAST-005/results.txt), the repetitions of the first part
  ([check](assets/VFAST-005/check-part1.json.gz), [control](assets/VFAST-005/control-part1.json.gz)) and of
  [the second](assets/VFAST-005/check-part2.json) without its list of requests.

## Run it again

```bash
scripts/aws/check run VFAST-005 --ref <branch>
```
