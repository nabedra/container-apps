# VUPD-001 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `c71c3127` (run from `3d08e3f7`, which adds only files under `docs/testing/`; same daemon) |
| Machine | AWS reference machine, `m7i.2xlarge`, 2026-12-24 00:37 to 00:48 UTC |
| Command | `scripts/aws/check run VUPD-001 --ref evidence/r125-aws` |
| Binaries (SHA-256, before the machine's test key) | A `9b99acc439aff4df275de0e096d20a6f60eae7dfd7fc7efbf9d448dbb786e18e`, B `8645d8eb0fa0f9b7c687860746ebbe0b098fd2dd9c7e8638d1989f16f3672d45`, control `ede357816cee7e3aacb49c56feff31654fb27e823276db13e62d23925b4d051d` |
| Result | the check only records; every item of the product run's analysis is `true` |

**Check changed.** The shared `releases()` refuses every daemon but that of `982a4fc9`, so the first run of this
record ended after a minute with nothing observed. `helpers/VUPD-001/merged.sh` replaces that refusal by a look
at the versions of A (1.2.5) and B (1.2.6); `helpers/VUPD-001/aws.sh` is the 1.2.4 script with that one added
line. Nothing else of the check changed. The `REF` file the run keeps still names `982a4fc9`.

| Sentence | Observed |
| --- | --- |
| 3 controllers and 2 workers on A, 4 pods behind a route, a local source serving B | Yes |
| Route and pod-address clients, every request 200 | 3,776 and 3,771 requests, 0 failed |
| A deploy every 5 s succeeds within 10 s, pods Ready | 38 of 38 Ready; slowest call 24 ms, slowest Ready 12.1 s |
| All 5 report B within 10 minutes | 108.1 s after the call |
| No two controllers restarting together; leader last; each after the one before | Yes: m2, m3, m1 (the leader), then m4, m5 |
| Container id and start time of the 4 pods unchanged | All 4 |
| `update.started`, one `update.machine_updated` each, `update.finished`, in order | Yes |
| Afterwards B everywhere, `idle`, no target; A refused as a peer | Yes; `incompatible_api`, 5 machines listed |
| A second `start` changes nothing and says up to date | Yes |
| `nca update status` prints what the SDK does | No difference |
| Control (no one-at-a-time wait) reports two controllers restarting together | Yes: m2 and m3 overlap |

As on `982a4fc9` (PASS).

## Rerun

```sh
scripts/aws/check run VUPD-001 --ref evidence/r125-aws
```
