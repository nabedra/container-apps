# Offline ingress regression

Release `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153`
passed all 42 status-count comparisons across 14 phases and three voters.
[Status-count observations](counts.ndjson)

After the count check drained worker m3, an unpinned app placed one Ready
replica each on m1, m2, and m4. After 12 seconds, all three controller gateways
returned exactly the three Ready IPv4 addresses for `count-dns-settled.internal`.
The drained worker's gateway returned NXDOMAIN. [Gateway replies](dns.ndjson)

Caddy 2.10.2 and CoreDNS 1.13.1 were running on m1 and m2 from their cached
image IDs. All machines and the registry shared a single internal Docker bridge,
and the inner Docker engines had no registry mirrors. The HTTP probe from m4
returned status 200 and the exact `vperf offline ingress\n` body through both
ingresses. [Container and HTTP observations](http.ndjson)

The fixture reset removed its API key and retained all four machines and the
offline registry in the running state.

## Reproduce

Run the helpers from the repository root in WSL. Use a prepared and reset
`nca-v3batch` fixture, with the Caddy and CoreDNS tags cached in its inner Docker
engines and the Docker registry mirror disabled. Set `NCA_BIN` to the release
binary under test.

```bash
suite=docs/testing/1.2.0/daemon/helpers/performance/VPERF-001
export NCA_BIN
export PYTHONPATH=sdk/python/src
sha256=$(sha256sum "$NCA_BIN" | cut -d' ' -f1)
bash "$suite/fixture.sh" enroll
result=0
python3 -B "$suite/check_cluster_counts.py" --sha256 "$sha256" >counts.ndjson || result=1
python3 -B "$suite/check_dns_gateways.py" --replicas 3 --settle 12 >dns.ndjson || result=1
python3 -B "$suite/check_offline_ingress.py" --sha256 "$sha256" >http.ndjson || result=1
bash "$suite/fixture.sh" reset
test ! -e /tmp/nca-v3batch-vperf/api_key
test "$result" -eq 0
```

The [count check](../../../../../helpers/performance/VPERF-001/check_cluster_counts.py)
leaves worker m3 drained. The [DNS check](../../../../../helpers/performance/VPERF-001/check_dns_gateways.py)
deploys three unpinned replicas and queries each machine's `nca0` gateway using
BusyBox `nslookup`. The [ingress check](../../../../../helpers/performance/VPERF-001/check_offline_ingress.py)
checks that the only outer network is internal and each inner engine has no
registry mirror. It matches the running Caddy and CoreDNS image IDs to the
cached tags and sends HTTP requests from m4 to m1 and m2 using a local Host
header. Both responses must have status 200 and the expected bytes.
