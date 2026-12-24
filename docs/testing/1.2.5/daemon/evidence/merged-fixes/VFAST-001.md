# VFAST-001 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS reference machine, `m7i.2xlarge`, run `1224-001303-4026654`, 2026-12-24 00:14 to 01:02 UTC |
| Command | `scripts/aws/check run VFAST-001 --ref merge/fixes-into-125` (`helpers/VFAST-001/aws.sh`, unchanged) |
| Binaries (SHA-256) | product `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`; 1.2.4 control `9bb602195590ed3f94b77c8f4279712ebd62ba95856634c120a6da0b72094c8d` |
| Result | the check only records |

| Build, part | samples | p50 | p95 | p99 | max | min |
| --- | --- | --- | --- | --- | --- | --- |
| Product (1) first deploy | 210 | **0.167** | **0.191** | 0.239 | 0.244 | 0.144 |
| Product (2) one more pod | 70 | **0.140** | **0.151** | 0.162 | 0.162 | 0.128 |
| 1.2.4 (1) | 210 | 0.340 | 0.401 | 0.427 | 0.446 | 0.272 |
| 1.2.4 (2) | 70 | 0.287 | 0.346 | 0.371 | 0.371 | 0.221 |

| Sentence | Observed |
| --- | --- |
| p50 at most 0.200 s and p95 at most 0.400 s in each part | Yes |
| A GET on each Ready event answers 200 | 210 of 210 and 70 of 70 |
| Before every repetition of (1) no container of the app, no sandbox of no app | 75 inventories, none flagged |
| At the end every pod has its declared CPU limit | `cpu.max` `25000 100000` for 0.25 on the pods read |
| Control p50 above 0.200 s in both parts | Yes: 0.340 and 0.287 |
| Not disturbed | No compiler; highest load 2.9 and 1.1 in the product's parts |

`release/1.2.5` at `982a4fc9` on the laptop was FAIL: p50 0.259 and 0.213 s, p95 0.308 and 0.228 s. No run of
that commit on this machine type is in the evidence, so how much of the difference is the machine and how much
the branch is not known. A bound for the laptop holds for the reference machine (owner, 2026-12-23).

## Rerun

```sh
scripts/aws/check run VFAST-001 --ref 57356e71
```
