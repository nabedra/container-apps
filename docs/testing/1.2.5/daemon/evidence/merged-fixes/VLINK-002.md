# VLINK-002 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS, `m7i.xlarge` spot, run `1224-002452-70311`, 2026-12-24 00:27 to 00:38 UTC |
| Command | `scripts/aws/check run VLINK-002 --ref 57356e71` (`helpers/VLINK-002/aws.sh`, unchanged) |
| Binaries (SHA-256) | product `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`; added route `2e8c6aa6efaad90099020dd9856b0747264d299afb092219ba76a95da16d8514`; control `b947f292e3a663f95da7e59f8b24dbb3fefb8aaea651be9b6d8e025cf5d20c5d` |
| Result | the check only records; all three parts ran to their end |

| Sentence | Observed |
| --- | --- |
| Cluster, firewall, website, link of scope `admin`, direct client | The committed fixture |
| (1) the same list direct and through the link: same statuses and error codes | 38 of 38 |
| ... same JSON fields and values apart from IDs, names, times, measured quantities | 35 equal; 3 differ only in `job_incarnation` (5 and 13), an ID, the same reading as before. Through the link no `date` header and no `transfer-encoding`, headers of the connection, as before |
| (2) every line, once and in order | `line 1` to `line 600`, none missing, none twice; 52 reads, all 200 |
| (3) `follow` refused with 400 | 400 `invalid`, also on events and run logs |
| (3) more than 4 MiB says to ask for less, the next request works | 413 `invalid` "ask for less"; `info` and `tail=10` then 200 |
| (4) the added route answers through the unchanged website | 200 `{"probe":true}` after 20.8 s |
| (5) 20 at once: the other 19 within 5 s | 19 of 19 |
| Control (one request after the other) fails (5) | 0 of 19 within 5 s |

As on `982a4fc9` (PASS).

## Rerun

```sh
scripts/aws/check run VLINK-002 --ref 57356e71
```
