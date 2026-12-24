# VUPD-002: a cluster finds and installs a new release by itself

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b` at `a77d87c70`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 07:45 to 08:36 UTC. Clusters of 3 Docker machines.
- Two legs, as `READINGS.md` has it: releases 1.2.5, 1.2.6 and 1.2.7, then 1.2.6, 1.2.7 and 1.2.8 (the product and two
  builds of the same code with higher numbers). "Release build as shipped" for 1.2.6 is part 1 of the second leg.
- Part 2 runs a build in which only the check interval is 60 s.

| Sentence | Result | From 1.2.5 | From 1.2.6 |
|---|---|---|---|
| Fresh cluster: daily update on, default source, next check at most 24 h after creation | PASS | 8.4 h (a 1.2.5 cluster) | 4.9 h (1.2.6 as shipped) |
| Two clusters made in the same minute: next checks more than 10 minutes apart | PASS | 656 min, first pair | 326 min, first pair |
| With no API call, B is on all 3 machines within 10 minutes of being published | PASS | 38 s | 43 s |
| C is then installed the same way | PASS | 43 s | 43 s |
| One request for `release.json` an interval, within 10 s of the named time | PASS | 7 of 7, 1.0 s after | 7 of 7, 0.15 s after |
| Source stopped for 3 intervals: status shows the failure and the next check, no machine changes | PASS | 186 s, 3 checks | 186 s, 3 checks |
| The first check after the source returns installs the release | PASS | 44 s after, installed at 65 s | 44 s, 59 s |
| `Updates(automatic=False)`: a newer release is not installed in 5 intervals, no request | PASS | 330 s, 0 requests | 331 s, 0 requests |
| `cluster.updates.start()` then installs it | PASS | 17 s | 17 s |
| Control: without the periodic check, B is not installed within 10 minutes | PASS (it failed as it should) | 602 s, 0 requests | 603 s, 0 requests |

- Control build: the release of the leg with `docs/testing/1.2.4/daemon/helpers/VUPD-002/final`'s control patch.
- One repair to the check before this run, after its trial: the last request counted by sentence 5 may belong to a time
  named less than 10 s before the window ends. The 1.2.4 analysis called it unmatched. Each named time still needs
  exactly one request (`helpers/shared-older/vupd.py`). In this run no request was unmatched.
- Timed sentences and the `date` fault of Ubuntu 26.04 (`%s.%3N` up to 0.9 s late): this run used those stamps for the
  publish, the marks and the polls. It can change no sentence: the closest are 186 s for 3 intervals of 60 s, 331 s for
  5, and 602 s for 10 minutes. The request times of sentence 5 come from the source and the daemon, not from `date`.
  Later runs take these stamps from bash.
- Attempts: 1 of 2.
- Files: `assets/VUPD-002/`, the analysis and control lines of both legs, the source's access logs and the status of the
  fresh clusters.

## Run it again

```bash
scripts/aws/check run VUPD-002 --ref <branch>
```
