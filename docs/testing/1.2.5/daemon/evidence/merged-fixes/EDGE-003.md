# EDGE-003 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS, `m7i.xlarge` spot, run `1224-002452-70311`, 2026-12-24, product run to 00:30, control to 00:37 UTC |
| Command | `scripts/aws/check run EDGE-003 --ref 57356e71` (`helpers/EDGE-003/aws.sh`, unchanged) |
| Binaries (SHA-256) | product `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`; control `4b2482d7e43224891e05a91b29b7455ef441517a7353eda237b14f07392e172e` |
| Result | `passed`: 258 of 258 assertions |

| Sentence | Observed |
| --- | --- |
| `nca setup` with options of a new cluster, and `nca join` on an enrolled machine, exit non-zero | 60 of 60 commands: 58 with 1, 2 with 2; slowest 0.04 s |
| Each names the cluster of the machine | Yes for the 58 the argument parser accepts; `--restore-authority` and `--restore-authority-sha256` without `--restore` are refused by the parser and name none, as before (`READINGS.md`) |
| TLS files, `config.json`, cluster id, machine ids, `uses_left`, running container ids equal before and after | Yes, every counted assertion on them held |
| Control: a build without the already-initialised check fails on the cluster id comparison | Yes: 12 cluster id assertions false, 174 of 258 failed, commands exited 0 |

As on `982a4fc9` (PASS, 258 assertions).

## Rerun

```sh
scripts/aws/check run EDGE-003 --ref 57356e71
```
