# VSTART-001 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS reference machine, `m7i.2xlarge` (8 CPUs, 32 GB, on demand), run `1224-001303-4026654`, 2026-12-24 00:14 to 00:20 UTC |
| Command | `scripts/aws/check run VSTART-001 --ref merge/fixes-into-125` (`helpers/VSTART-001/aws.sh` of 1.2.4, unchanged) |
| Product binary | SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`, `nca 1.2.5` |
| Control binary | 1.2.3 (`e7db1b6f`), SHA-256 `f8df1ff8ea9568f580baf29f58707a17ec27efcbeebd1812f181904d25d43f22` |
| Result | `passed` |

210 samples each, seconds:

| | min | p50 | p95 | p99 | max | over 1.000 s |
| --- | --- | --- | --- | --- | --- | --- |
| Product | 0.152 | 0.170 | **0.191** | 0.194 | 0.197 | 0 |
| Control 1.2.3 | 0.922 | 1.337 | **1.901** | 2.912 | 2.927 | 209 |

A bound in time that a record gives for the laptop holds for the reference machine (owner, 2026-12-23).

| Sentence | Observed |
| --- | --- |
| 3 machine containers of 4 CPUs and 4 GiB, release build | Yes (the fixture's three controllers) |
| Nothing else running; load below 8 at the start of each counted part | A machine of its own; 2.01 and 2.99 |
| Image present and no app container before every repetition | Yes, none of the repetitions lacked it or had a container |
| 5 warm-ups, 70 counted, watch before the deploy, remove, wait until gone | Yes, 210 samples in each part |
| p95 at most 1.000 s | Yes: 0.191 s |
| Minimum, p50, p95, p99, maximum; no sample discarded | Table above; none reached the 30 s cap |
| A GET on each Ready answers 200 | 210 of 210, sent 3.7 ms (median) and at most 10 ms after the event |
| A pod is never Ready before its port accepts (specification) | True as far as the GET sees |
| No image pull event during the counted part | 0; the later control pull was seen on all three machines |
| No container for the app before the deploy | 225 creates, none before its send, no other container |
| Control p95 above 1.000 s | Yes: 1.901 s |
| Evidence; whole check under 45 minutes | Kept by the run; 321 s |

Compared with `release/1.2.5` at `982a4fc9` (PASS on the laptop, p50 0.259 s, p95 0.308 s) this is faster, on
another machine. No run of `982a4fc9` on an `m7i.2xlarge` is in the evidence.

## Rerun

```sh
scripts/aws/check run VSTART-001 --ref 57356e71
```
