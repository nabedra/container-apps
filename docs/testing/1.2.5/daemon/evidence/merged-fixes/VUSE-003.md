# VUSE-003 on the merged branch

2026-12-24. Verdict: **PASS**. The run ended at 01:13 UTC and its result lines were read then: the check has 119 lines OK and none false, and the control fails on 18 lines, because its stored rows change in every failed window.

- Product: `merge/fixes-into-125` at `57356e71` (built as `e25f0c8a`, a script under `docs/` more).
- Run [51470993510](https://github.com/nabedra/container-apps/actions/runs/51470993510): check and control, in one job with VUSE-002 (`helpers/VUSE-002/merged/run.sh`).

## Rerun

```bash
gh workflow run record.yml -f record=VUSE-002 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-002/merged/run.sh "$RECORD_OUT"'
```
