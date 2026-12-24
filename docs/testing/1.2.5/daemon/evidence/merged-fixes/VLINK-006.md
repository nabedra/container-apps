# VLINK-006 on the merged branch

2026-12-24. Verdict: **PASS**. The run ended at 01:16 UTC and its result lines were read then: the check ends with status 0 and no violation; the control ends with status 1, with 2 to 4 of 200 answers in each seed that do not match their change.

- Product: `merge/fixes-into-125` at `57356e71` (built as `e25f0c8a`, a script under `docs/` more).
- Run [51476006909](https://github.com/nabedra/container-apps/actions/runs/51476006909): the committed `helpers/VLINK-006/second/run.sh` with `REF=57356e71`, the check and then the control.

## Rerun

```bash
H=docs/testing/1.2.5/daemon/helpers/VLINK-006/second
gh workflow run record.yml -f record=VLINK-006 -f ref=evidence/r125-core1 \
  -f command="REF=57356e7146a22e2ca35aa1c844bebf12dd14390b bash $H/run.sh \"\$RECORD_OUT/check\""
# the control: the same with  $H/control.patch  after the output directory
```
