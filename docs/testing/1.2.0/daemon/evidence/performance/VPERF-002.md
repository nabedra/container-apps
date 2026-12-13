# VPERF-002 deployment cost

PASS on 2026-12-12. The local WSL2 fixture had three healthy voters and one worker, each limited to two CPUs and 3 GiB. The candidate was `nca 1.2.0` from the working tree based on `9b8f5b2`, with binary SHA-256 `466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10` on all four machines. Every machine had the local BusyBox image cached at `sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f`.

The measurement warmed one HTTPS connection to the leader and timed each request through the complete response, outside the SQLite probes. At each size, 20 previews preceded 20 distinct updates to pre-seeded declarations. The one-resource request updated one app. The 10- and 100-resource requests updated 4 and 49 apps respectively, the same number of jobs, one webhook and one price sheet. Apps had zero replicas and jobs had manual triggers. The webhook subscribed to failures of job runs and targeted the local fixture network.

| Resources | Phase | Requests | Request bytes | Response bytes | p50 ms | p95 ms | Max ms |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | Preview | 20 | 492 | 1,030 | 10.607 | 15.595 | 20.291 |
| 1 | Write | 20 | 493 | 287–289 | 29.941 | 34.237 | 46.493 |
| 10 | Preview | 20 | 3,943 | 6,396–6,397 | 19.817 | 24.393 | 29.946 |
| 10 | Write | 20 | 3,944 | 1,966–1,970 | 67.518 | 154.049 | 193.663 |
| 100 | Preview | 20 | 44,128 | 70,839–70,840 | 207.916 | 291.649 | 297.197 |
| 100 | Write | 20 | 44,129 | 18,529–18,530 | 285.869 | 335.558 | 352.198 |

Percentiles use nearest rank. Byte counts describe the JSON bodies. All 120 requests returned HTTP 200 within the 30 s budget. Before and after every preview, the leader had the same applied index and the same logical table contents, including deployment, revision, event and idempotency records. The review response described every requested change and returned the cached digest for every workload. Each write advanced the committed revision once and added one deployment row and one revision history row per changed resource. Phase-boundary table counts and per-request deltas are in the raw trace.

The two-call control added two deploy entries. All three voters applied the same 62 deploy entries from the timed write and control phases. The observed Raft interval also contained 63 webhook protocol entries and one idempotency expiration, which the trace records by command type. The harness removed its declarations and signing secret, restored the pre-run price sheet state, and rechecked fixture health.

- [Benchmark runner](../../helpers/performance/VPERF-002/bench.py)
- [Raw results and fixture metadata](assets/VPERF-002/benchmark.jsonl)

From the repository root in WSL or Linux, enroll the [local fixture](../../helpers/shared/README.md) and run this with exclusive use of its declarations.

```bash
PYTHONPATH=sdk/python/src python3 docs/testing/1.2.0/daemon/helpers/performance/VPERF-002/bench.py > benchmark.jsonl
```
