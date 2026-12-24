# VUPD-005 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `c71c3127` (run from `3d08e3f7`, which adds only files under `docs/testing/`; same daemon) |
| Machine | AWS reference machine, `m7i.2xlarge`, run `1224-003708-139537`, 2026-12-24 00:37 to 01:01 UTC |
| Command | `scripts/aws/check run VUPD-005 --ref evidence/r125-aws` |
| Binaries (SHA-256, before the machine's test key) | A `9b99acc439aff4df275de0e096d20a6f60eae7dfd7fc7efbf9d448dbb786e18e`, B `8645d8eb0fa0f9b7c687860746ebbe0b098fd2dd9c7e8638d1989f16f3672d45`, A with pause points `0b38269ca87746d3168b1981a9c1fb18ded81b1e969b065f353069ec7305633d`, control `279c12fa43f920228d2e172444cd0bd8effad5582bea67cf28882693cfb20cc6` |
| Result | `passed` |

**Check changed** as described in `VUPD-001.md`: only the refusal of every daemon but `982a4fc9`'s was replaced
by a look at the versions of A and B. The first run ended on that refusal with nothing observed.

| Sentence | Observed, scenarios a to f |
| --- | --- |
| 3 controllers, 1 worker, the source at 2 MB/s; kills at the six points | Each kill landed on its point |
| The binary is A or B exactly and `nca version` runs | All six |
| Active again within 2 minutes | 2.4, 2.6, 2.4, 2.3, 31.2 (container stopped 30 s) and 2.2 s |
| All 4 on B within 10 minutes of the start, no call after the kill | 93, 90, 90, 90, 121 and 86 s |
| Status `idle`, no target | All six |
| One `update.started`, one `update.finished`, one `machine_updated` per machine | All six |
| The app answers every request | 0 failed in each (1,135 to 1,490 sent) |
| (f) the leader killed while another moves | m2 led on; nothing lost or repeated |
| Control (writes in place) leaves a file that is neither A nor B, and the check reports it | Yes: sentences 1 and 2 did not hold |

As on `982a4fc9` (PASS).

## Rerun

```sh
scripts/aws/check run VUPD-005 --ref evidence/r125-aws
```
