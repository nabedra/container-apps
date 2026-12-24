# VFAST-003 on the merged branch

**Verdict: PASS** (before: PASS on `release/1.2.5`). The control was not run again: it is a build of
`release/1.2.4`, which the merge does not change; its run is 51281168326.

- Commit: `merge/fixes-into-125` at `57356e71`. Release binary `nca 1.2.5 (admin API v3)`, 39,258,712 bytes,
  SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`.
- Run: [51470647592](https://github.com/nabedra/container-apps/actions/runs/51470647592), one GitHub runner,
  one machine container of 4 CPUs and 4 GiB, 2026-12-24. Run once, the check unchanged.

| Sentence | Observed |
|---|---|
| One machine, 4 CPUs and 4 GiB, release build, load below 8 at the start of each part | True: the six parts started at 1.39, 0.95, 0.38, 0.48, 0.40, 0.15 |
| Measure empty, deploy 1,000 apps at `scale=0`, wait, measure again | 1,000 deploys in 7.8 s; 1,000 apps and no app container before and after |
| (1) p50 of a pod start at most 1.25 times | True: 0.1446 s against 0.1374 s, 1.05 times, 30 of 30 ready in both |
| (2) idle daemon CPU over 60 s at most 1.5 times | True: 0.517 s against 0.464 s, 1.11 times |
| (3) resident memory at most 40 MB more | True: 114,264 kB against 83,376 kB, 31.6 MB more (36.2 MB before). Highest reading of the run 118,480 kB |
| Report all six values | Above |
| Control: `release/1.2.4` fails (2) | Not run again. Run 51281168326: 7.0 times |

The daemon's journal holds no `WARN` or `ERROR` line (two `WARN` lines before). CPU with 1,000 apps was
0.78 times the empty cluster's before and 1.11 times here: inside the bound; one run, not looked into.

## Rerun

```bash
gh workflow run record.yml -f record=VFAST-003 -f ref=57356e7146a22e2ca35aa1c844bebf12dd14390b \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VFAST-003/run.sh product "$RECORD_OUT"'   # and: control
```
