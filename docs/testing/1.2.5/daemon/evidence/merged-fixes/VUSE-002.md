# VUSE-002 on the merged branch

2026-12-24. Verdict: **PASS**. The run ended at 01:13 UTC and its result lines were read then: the check has 257 lines OK and none false over its ten seeds, and the control (a build that loses the rows of failed deliveries) fails on 4 lines, missing usage among them.

- Product: `merge/fixes-into-125` at `57356e71` (built as `e25f0c8a`, a script under `docs/` more).
- Run [51470993510](https://github.com/nabedra/container-apps/actions/runs/51470993510): check and control, in one job with VUSE-003 (`helpers/VUSE-002/merged/run.sh`).

## Rerun

```bash
gh workflow run record.yml -f record=VUSE-002 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VUSE-002/merged/run.sh "$RECORD_OUT"'
```
