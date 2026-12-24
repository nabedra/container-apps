# VUSE-003 on the merged branch

2026-12-24. Verdict: **PENDING**. The run had not finished when the round ended (01:10 UTC); nothing of it was read.

- Product: `merge/fixes-into-125` at `57356e71` (built as `e25f0c8a`, a script under `docs/` more).
- Run [51470993510](https://github.com/nabedra/container-apps/actions/runs/51470993510): check and control, in one job with VUSE-002 (`helpers/VUSE-002/merged/run.sh`).
- To finish: read the run's result lines and artifact. Do not dispatch it again before that.

## Rerun

```bash
gh workflow run record.yml -f record=VUSE-002 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-002/merged/run.sh "$RECORD_OUT"'
```
