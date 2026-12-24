# VUPD-002 on `merge/fixes-into-125`: PENDING, not run

Not started. The check needs four builds of its own and about 35 minutes on a machine, more than was left before
the end of the round. Verdict on `release/1.2.5` at `982a4fc9`: PASS. `helpers/VUPD-002/aws.sh` in this
directory's 1.2.5 tree is ready and has not been run.

## Rerun

```sh
scripts/aws/check run VUPD-002 --ref evidence/r125-aws
```
