# VUPD-004 on `merge/fixes-into-125`: PENDING, not run to its end

| | |
| --- | --- |
| Commit | `c71c3127` (run from `3d08e3f7`, same daemon) |
| Machine | AWS reference machine, run `1224-003708-139537`, 2026-12-24 00:37 to 01:06 UTC |
| Command | `scripts/aws/check run VUPD-004 --ref evidence/r125-aws` |

The run was ended at the end of the round, while its control was running. The analysis comes after all five
runs, so no sentence was judged. No failure had been reported. The first try ended on the refusal described in
`VUPD-001.md`. Verdict on `release/1.2.5` at `982a4fc9`: PASS.

## Rerun

```sh
scripts/aws/check run VUPD-004 --ref evidence/r125-aws
```
