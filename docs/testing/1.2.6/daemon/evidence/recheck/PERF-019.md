# PERF-019: a route serves a new image after an update

**FAIL**, 2026-12-24, 1.2.6 at `fab6016a3`. The sentence that fails: "both medians are at most 1.5 times those of
k3s", for the first response from the new image. The comparison fails for the same reason on 1.2.5: both hold a new
pod for 10 s before it gets traffic (`HEALTHY_HOLD_MS = 10_000` at `5deee38c` and at `fab6016a3`), and k3s does not.

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 08:24 to 08:36 UTC, load 1.6 at most. Three controllers, 4 CPUs and 4 GiB
  each, the client in a fourth container. k3s `v1.33.6+k3s1` (1 server, 2 agents, its bundled Traefik) after the `nca`
  cluster was removed.
- One warm-up, then 7 changes between two images; 50 requests a second.

| Sentence | Result | `nca` | k3s |
|---|---|---|---|
| First response from the new image within 16 s median and 20 s at most | PASS | 10.26 s median, 10.28 s at most | 3.01 s, 3.64 s |
| Last response from the old image within 40 s median and 50 s at most | PASS | 10.24 s, 10.26 s | 25.93 s, 26.12 s |
| First response: median at most 1.5 times k3s | **FAIL** | 3.40 times | |
| Last response: median at most 1.5 times k3s | PASS | 0.40 times | |
| Before each change, 10 s of the old image alone from both instances | PASS | 8 of 8 | 8 of 8 |
| Failed responses, counted and reported | PASS | 0 | 0 |
| Competitor in the same run, versions and hardware recorded, under 30 minutes | PASS | 12 minutes | |

- As `READINGS.md` has it, judged as written. Without the 10 s hold the first response would take 0.26 s, 0.09 times
  k3s. That changes no verdict.
- 1.2.5 was not measured by this run.
- The row has no negative control.
- Attempts: 1 of 2.
- Files: [run log](assets/PERF-019/check.log), [the 7 pairs of times](assets/PERF-019/results.json), response
  timelines of [`nca`](assets/PERF-019/timeline-nca.txt.xz) and [k3s](assets/PERF-019/timeline-k3s.txt.xz).

## Run it again

```bash
scripts/aws/check run PERF-019 --ref <branch>
```
