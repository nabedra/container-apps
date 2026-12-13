# VDEP-002 mixed deployment

On 2026-12-12, the working tree based on `9b8f5b2` ran on WSL2 6.18.58.1 with three Debian Docker controllers and one worker. The `nca 1.2.0` executable SHA-256 was `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10`. A disposable registry on the fixture network supplied the BusyBox manifest `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f`.

All 24 orders of an app, a job with an outgoing grant to the app, a webhook and a price sheet produced identical normalized declarations, resolved pins and change records when applied to the same absent resource set. A read-only count of the state database on each of the three controllers found one deployment row for every changed revision in the order and snapshot runs.

Each of the three readers saw only zero or ten declarations across 592 observations and all 20 atomic batches. The split-write control exposed exactly five declarations to all readers between writes. The readers targeted a 10 ms interval. Request or host scheduling overruns stretched the measured intervals to a median of 10.135 ms and a maximum of 88.685 ms. All six malformed requests with valid first declarations failed with their original error positions. Each before/after comparison covered cluster status, declarations, the unrelated app's status, pod list, sources and history, and the complete event ID sequence.

- [Reproducer](../../helpers/coordination/VDEP-002/batch.py)
- [Read-only deployment count](../../helpers/coordination/VDEP-002/verify_commits.sh)
- [Raw results](assets/VDEP-002/batch.jsonl)
- [Deployment counts](assets/VDEP-002/deployment-counts.txt)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
helper=docs/testing/1.2.0/daemon/helpers/shared/live.sh
test_dir=docs/testing/1.2.0/daemon/helpers/coordination/VDEP-002
bash "$helper" prepare && bash "$helper" enroll
bash "$helper" client m2 python3 - < "$test_dir/batch.py" > batch.jsonl
bash "$test_dir/verify_commits.sh" batch.jsonl
```

## Optimized release recheck

The recheck used `nca-v3check` with controllers m1, m2 and m4 and worker m3. The `nca 1.2.0` executable SHA-256 was `7c75af816c239c22127b5213ba7006b7341cfef84fa2ddc3134ceee050836acb`.

All 24 declaration orders produced equal normalized declarations, pins and changes. Each voter held exactly one deployment row for each of the 46 recorded revisions. Across 381 observations in the 20 atomic batches, each voter saw only zero or ten declarations. All three saw five in the split-write control. Polls targeted 10 ms and ran at a median interval of 10.152 ms and a maximum of 71.736 ms. The six invalid requests preserved revision 435, all 884 event IDs, and the resource, pod, source and history snapshots.

The Python SDK sent ordinary updates through follower m2, timing each call from submission to receipt. Each size used five warm-ups and 30 measured calls on already-deployed, scale-zero apps. Every update committed exactly one revision. The registry tag moved after the initial deploy, and the updates kept the original digest with zero tag lookups.

| Apps per update | Median | p95 | Maximum |
|---:|---:|---:|---:|
| 1 | 17.354 ms | 22.454 ms | 24.620 ms |
| 10 | 23.294 ms | 29.012 ms | 29.424 ms |

A matching deploy token committed both allowed app updates in revision 72. Adding an app outside its scope returned `403 forbidden` and preserved all three app declarations, their history, pods and grants, the cluster revision, and all 405 event IDs. The rejected request made zero tag lookups.

- [Mixed deployment trace](assets/VDEP-002/batch-7c75af8.jsonl)
- [Deployment counts by voter](assets/VDEP-002/deployment-counts-7c75af8.txt)
- [Cached update timings and scoped batch results](assets/VDEP-002/cached-updates-7c75af8.jsonl)
- [Cached update and scoped batch reproducer](../../helpers/coordination/VDEP-002/cached_updates.py)

```bash
export LIVE_PREFIX=nca-v3check LIVE_SUBNET_PREFIX=172.31.238
export NCA_BIN=/home/dev/.cache/nca120-cargo/release/nca
suite=docs/testing/1.2.0/daemon
helper=$suite/helpers/shared/live.sh
coord=$suite/helpers/coordination
export PYTHONPATH=sdk/python/src:$coord PYTHONDONTWRITEBYTECODE=1
bash "$helper" clean && bash "$helper" prepare && bash "$helper" enroll
python3 "$coord/VDEP-002/cached_updates.py" > cached-updates-7c75af8.jsonl
bash "$helper" client m2 python3 - < "$coord/VDEP-002/batch.py" > batch-7c75af8.jsonl
bash "$coord/VDEP-002/verify_commits.sh" batch-7c75af8.jsonl > deployment-counts-7c75af8.txt
```
