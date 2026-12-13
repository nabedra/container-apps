# Cluster status counts and DNS diagnostics

The [live SDK check](../../../../../helpers/performance/VPERF-001/check_cluster_counts.py)
reads the full app and pod lists immediately before and after each accepted
`cluster.status()` observation. It compares `pod_count` with the sum of those app
pod lists and checks the app and machine counts against their lists. The fixture
has three voters and a worker. Each phase is checked through all three voter
endpoints. The job check requires an active attempt in the worker's machine pod
list before checking the app pod total.

All 42 observations matched on release binary `2d2f953a33d0012a373891eca84fd279c7c3ef2afa0dcb16d5ee5f943a7d0a9b`.
The 14 phases cover empty and removed apps, three unplaced replicas, a zero-scale
app, an active standalone job, a held surge with old and new generations, scale-down
draining, stop and start, app and follower-daemon restarts, and worker evacuation.
The fixture reset removed its API key and retained the four machines and offline
registry. [Redacted live observations](live.ndjson)

To reproduce, use a prepared and reset offline fixture from the repository root
in WSL. Point `NCA_BIN` at the candidate release binary.

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
work=/tmp/nca-v3batch-vperf
export NCA_BIN
sha256=$(sha256sum "$NCA_BIN" | cut -d' ' -f1)
bash "$suite/fixture.sh" enroll
result=0
PYTHONPATH=sdk/python/src python3 -B "$suite/check_cluster_counts.py" --sha256 "$sha256" >counts.ndjson || result=$?
bash "$suite/fixture.sh" reset
test ! -e "$work/api_key"
test "$result" -eq 0
```

## DNS diagnostics

The worker answered for the app pinned to it. A separate three-replica app had
one Ready pod on each of m1, m2, and m4 after m3 was drained. In the immediate
query and a fresh deployment queried 12 seconds after readiness, m1 and m2
returned NXDOMAIN and m4 returned the exact three Ready addresses. The drained
worker also returned NXDOMAIN for those deployments.
[Pinned app](dns-gateways.txt) · [Immediate query](dns-three-replicas.ndjson) ·
[Settled query](dns-three-replicas-settled.ndjson)

The m1 and m2 gateway DNS listeners were bound while the ingress proxy
containers were absent. Even with both proxy image tags present, Docker
attempted to reach Docker Hub during proxy resolver startup. The offline
fixture resolver refused the lookup and the attempt repeated about every
five seconds.
[Cached images and listeners](dns-resolver-state.txt) · [Current-run resolver errors](dns-resolver-errors.txt)

Run the [gateway diagnostic](../../../../../helpers/performance/VPERF-001/check_dns_gateways.py)
on an enrolled, idle fixture. The command uses four replicas to cover each
gateway on a freshly enrolled fixture. Use `--replicas 3` if one machine has
already been drained.

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
PYTHONPATH=sdk/python/src python3 -B "$suite/check_dns_gateways.py" --replicas 4
```
