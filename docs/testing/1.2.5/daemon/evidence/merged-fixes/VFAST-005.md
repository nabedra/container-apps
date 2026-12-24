# VFAST-005 on the merged branch

**Verdict: PASS** (before: PASS on `release/1.2.5`). The control was not run again: it is a build of
`release/1.2.4`, which the merge does not change; its run is 51281157355.

- Commit: `merge/fixes-into-125` at `57356e71`. Release binary `nca 1.2.5 (admin API v3)`, SHA-256
  `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`.
- Run: [51470658020](https://github.com/nabedra/container-apps/actions/runs/51470658020), GitHub runner,
  3 machine containers, 2026-12-24. Run once, the check unchanged.

| Sentence | Observed |
|---|---|
| Live cluster of 3, release build, load below 8, ingress on machine 1 only | True: load 1.75 and 1.54 at the starts; `ingress` on m1 alone, `FORWARD DROP` on all three |
| 40 repetitions: Ready event to first `200`, nearest-rank p95 at most 0.3 s | True: min 12.9, p50 32.2, p95 92.7, max 108.9 ms; 0 of 40 over, 40 of 40 with the right body, no other answer before the first `200` (all 40 pods on m2). p95 before: 72.2 ms |
| 20 repetitions: a failing pod's last request at most 0.3 s after the not-ready event in 19 of 20 | True, 20 of 20: min 26.7, p50 55.3, p95 118.3, max 143.9 ms; all requests `200`; neither pod restarted |
| Report minimum, p50, p95 and maximum | Above |
| Control: `release/1.2.4` reports a p95 above 0.3 s in the first part | Not run again. Run 51281157355: 482.2 ms |

No `WARN`, `ERROR` or `panicked` line in the three journals.

## Rerun

```bash
gh workflow run record.yml -f record=VFAST-005 -f ref=57356e7146a22e2ca35aa1c844bebf12dd14390b \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VFAST-005/run.sh check "$RECORD_OUT"'   # and: control
```
