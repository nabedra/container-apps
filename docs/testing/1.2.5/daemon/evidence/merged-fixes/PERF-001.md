# PERF-001 on the merged branch: the binary's size only

2026-12-24. Verdict: **FAIL**, as on `release/1.2.5`, whose reasons stay. The record's check was **not run** here; only
the release binary was measured.

- Product: `merge/fixes-into-125` at `57356e71` (built as `e25f0c8a`, a script under `docs/` more).
- Run [51470982808](https://github.com/nabedra/container-apps/actions/runs/51470982808) and the other runs of this
  round: `cargo build --release --locked` gives 39,258,712 bytes, SHA-256
  `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`.
- Bound 40 MB: **under it**, by 741,288 bytes. Before: 38,835,608; growth 423,104 bytes.
- Computed from the sizes the earlier note gives, not measured again: 0.29 times Nomad's binary, 0.53 times k3s's
  (before 0.52, bound 0.5: still over).
- Install footprint, disk, the need for `wireguard-tools`: not measured, so no statement on whether they changed.

## Rerun

```bash
gh workflow run record.yml -f record=PERF-001 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/PERF-001/final/run.sh "$RECORD_OUT"'
```
