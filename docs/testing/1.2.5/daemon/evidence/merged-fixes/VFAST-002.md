# VFAST-002 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS reference machine, `m7i.2xlarge`, run `1224-001303-4026654`, 2026-12-24 00:14 to 00:23 UTC |
| Command | `scripts/aws/check run VFAST-002 --ref merge/fixes-into-125` (`helpers/VFAST-002/aws.sh`, unchanged) |
| Product binary | SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`, `nca 1.2.5` |
| Control binary | 1.2.4 (`573ac3c5`), SHA-256 `9bb602195590ed3f94b77c8f4279712ebd62ba95856634c120a6da0b72094c8d` |
| Result | the check only records; read against `EXPECTED.md` below |

| Sentence | Observed | `982a4fc9`, laptop |
| --- | --- | --- |
| 3 Docker machines, release build, load below 8 at the start | Yes, load 0.65; no compile job | 7.80 |
| Image exits within 1 s of SIGTERM, on every machine | At most 0.059 s; one image ID on all three | 0.098 s |
| `scale=12` behind a route, 50 requests a second | 50.0 a second | the same |
| (1) all 12 new pods Ready at most 5 s after the call | **0.761 s** at the event watch (0.790 s by polling) | 1.023 s |
| (1) at most 25 s after it no old container runs | 0 old and 12 new at 25.0 s; the last old one died at 11.563 s | 11.888 s |
| (1) 0 requests failed | 0 of 1,503 | 0 of 1,505 |
| (1) at least 12 pods ready, polled every 200 ms | 150 polls, fewest 12 | the same |
| (2) the rollout is reported failed | at 12.164 s, crash loop, exit code 1 | 12.184 s |
| (2) all 12 pods of version 2 keep their containers for 60 s, 0 failed | 72 s, none died; 0 of 3,608 | 0 of 3,609 |
| (3) room for only 2 extra pods | one slot on m1 and one on m2 after the fillers | the same |
| (3) version 4 ends with all 12 new | ready at 63.464 s, 12 running, all of version 4 | 64.485 s |
| (3) 0 failed, never more than 14 pods | 0 of 3,673; at most 14 containers and 14 pod rows | 0 of 3,725, 14 |
| One run of each | Yes | |
| Control: (1) on 1.2.4 takes more than 100 s | 135.7 s until ready (12th new pod at 124.6 s), 10 old still running at 25 s, 0 of 7,036 failed | 141.7 s |

No old container stopped less than 10 s after the last new pod was ready (first at 11.053 s).

## Rerun

```sh
scripts/aws/check run VFAST-002 --ref 57356e71
```
