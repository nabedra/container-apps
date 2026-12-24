# VUSE-001 on the merged branch

2026-12-24. Verdict: **PASS**. One run with its control, nothing rerun.

- Product: `merge/fixes-into-125` at `57356e71`; the run built `e25f0c8a`, which adds one script under `docs/`.
- Run [51470982808](https://github.com/nabedra/container-apps/actions/runs/51470982808): GitHub runner, Ubuntu 26.04.1,
  4 CPUs. Release binary 39,258,712 bytes, SHA-256
  `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`, `nca 1.2.5`.
- Check: the committed `helpers/VUSE-001/final/runner.sh`, unchanged.

| Sentences of the pass criteria | In-process test (41 `OK`, no `FAIL`, 2 tests passed) | 3 Docker machines |
|---|---|---|
| receiver answers `200`, no batch twice, `every` 10 s | 50 requests, 50 batches | 22 requests, 22 ids, 0 undelivered |
| `pod_ms` of 3 pods against the event log (75 ms) | 186024 = 186024.0 | 192379 = 192379.0 |
| CPU reserved core ms (37.5) | 93010 / 93012.0 | 96189 / 96189.5 |
| memory MiB ms (19200) | 47622144, equal | 49249024, equal |
| pod pending 30 s adds nothing | 0 records | 0 records |
| job of 20 s in `job` records, equal to `JobRun.usage` | true | true, 4 records |
| both labels and the machine labels on every record | true | true, 8 records |
| `start` equals the `end` before; no zero | true | 5 series, 42 records, no break, no zero |
| `held` before the stop: 3 pods, 1.5 cores, 805306368 bytes | true | true |
| relabel restarts no pod; `a` before, `b` after, sum whole | true | not asked there |
| 10Gi volume, 60 s stopped: `disk_mib_ms` within 25 ms | true, 6 records | not asked there |
| machine records: allocatable x (`end` - `start`) | true, 13 records each | 0 of 30 off by more than 1 |
| batches verify, a changed byte fails | 50 of 50 | 22 of 22 |
| no webhook: `usage_days` empty after 60 s | true, on 3 controllers | not asked there |

**Negative control** (`meter-at-readiness.patch`, the first test): failed, exit 101. The three sums of `usage-a` were
outside: `pod_ms` -47074, CPU -23538.5, memory -12050944.

**Does usage differ from the event log on this build?** No difference was seen. The largest difference of a sum over
whole intervals was 2 core ms (CPU); `pod_ms` and memory differed by 0, in the test and on the machines. The 32 and
42 ms seen once in CI did not occur. This run does not say why CI saw them.

Beside the pass criteria: two live records whose window holds the end of the pods are under `pods x window`, as in the
earlier runs; against the time the pods existed they are within 4 ms.

## Rerun

```bash
gh workflow run record.yml -f record=VUSE-001 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-001/final/runner.sh "$RECORD_OUT"'
```
