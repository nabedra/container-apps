"""Use the same digest and machine limits for hosted network measurements."""

import csv
import json
import os
import queue
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_workloads import wait_for


IMAGE = os.environ["NCA_PERF_NET_IMAGE"]
ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])
CLIENT = os.environ["PERF_CLIENT_CONTAINER"]
APP = "netperf"
DOMAIN = "perf-net.live.test"
ENDPOINT_CPUS = "1"
ENDPOINT_MEMORY = "256m"
ENDPOINT_BYTES = 256 * 1024**2
NGINX = """worker_processes 1;
events { worker_connections 1024; }
http {
    access_log /tmp/perf-access;
    server {
        listen 8080;
        add_header X-Backend $hostname;
        location / { root /fixture; try_files /body =404; }
    }
}
"""


def pod(name, count=1, on=None, http=False):
    row = {"name": name, "image": IMAGE, "replicas": count,
           "command": ["sleep", "infinity"], "resources": {"cpu": .05, "memory": "32Mi"}}
    if on:
        row["placement"] = {"selector": {"labels": {"perf-net-host": on}}}
    if http:
        row.update(command=["sh", "-ec", "cat >/tmp/perf.nginx <<'CONF'\n" + NGINX
                            + "CONF\nexec nginx -c /tmp/perf.nginx -g 'daemon off;'"],
                   ports=[8080], readiness={"type": "http", "path": "/", "port": 8080, "interval": "1s"})
    return row


def performance_pod(name, count=1, on=None, *, http=False):
    workload = pod(name, count, on, http)
    workload["resources"]["limits"] = {"cpu": float(ENDPOINT_CPUS), "memory": "256Mi"}
    return workload


def endpoint_cgroup(runner):
    quota, period = runner("cat", "/sys/fs/cgroup/cpu.max").split()
    limit = runner("cat", "/sys/fs/cgroup/memory.max").strip()
    assert quota == period and int(limit) == ENDPOINT_BYTES, (quota, period, limit)
    return {key: int(value) for key, value in (line.split() for line in
            runner("cat", "/sys/fs/cgroup/cpu.stat").splitlines())}


def link_from(runner, device):
    link = json.loads(runner("ip", "-j", "-s", "link", "show", "dev", device))[0]
    stats = link.get("stats64", link.get("stats"))
    assert stats, link.keys()
    return link["mtu"], stats["tx"]["packets"], stats["rx"]["packets"]


def setup(fleet, pods, ingress=False, distinct=True):
    members = fleet.members()
    fleet.machine_names = {r["id"]: m for m, r in members.items()}
    for machine, row in members.items():
        fleet.driver.request("POST", f"/v1/machines/{row['id']}:label",
                             {"labels": {"perf-net-host": machine}})
    app = {"name": APP, "placement": {"strategy": "spread", "distinct_machines": distinct}, "pods": pods}
    if ingress:
        app["routes"] = [{"name": "perf", "target": "web:8080", "domain": DOMAIN, "https": False}]
    fleet.driver.request("PUT", "/v1/blueprint", {"apps": [app]})
    output = {}
    for spec in pods:
        name, count = spec["name"], spec["replicas"]

        def all_ready():
            rows = fleet.driver.request("GET", f"/v1/apps/{APP}/pods/{name}/instances")["items"]
            return rows if len(rows) == count and all(r["status"] == "Ready" for r in rows) else None

        output[name] = wait_for(all_ready, f"{name} Ready", timeout=120)
    return output


def run_in(fleet, instance, *args, data=None, detached=False):
    path = instance["id"]
    machine = fleet.machine_names[instance["machine_id"]]
    containers = fleet.exec(machine, "docker", "ps", "-q", "--filter", f"label=nca.alloc={path}").stdout.split()
    assert len(containers) == 1, (path, containers)
    return fleet.exec(machine, "docker", "exec", "-d" if detached else "-i",
                      containers[0], *args, data=data).stdout


def nic_sample(fleet, machine, device):
    return link_from(lambda *args: fleet.exec(machine, *args).stdout, device)


def measure_transport(label, exec_client, ip, counters=None, exec_server=None, sender_device="eth0"):
    series = {}
    if exec_server:
        print(f"PERF-016 {label} sender_cgroup={endpoint_cgroup(exec_client)} "
              f"receiver_cgroup={endpoint_cgroup(exec_server)} endpoint_cpus={ENDPOINT_CPUS} "
              f"endpoint_memory_bytes={ENDPOINT_BYTES}")
    for streams in (1, 4):
        exec_client("iperf3", "-c", ip, "-P", str(streams), "-t", "5")
        rates = []
        for repetition in range(5):
            before = counters() if counters else None
            sender = link_from(exec_client, sender_device) if counters else None
            received = endpoint_cgroup(exec_server) if exec_server else None
            submitted = endpoint_cgroup(exec_client) if exec_server else None
            result = exec_client("iperf3", "-c", ip, "-P", str(streams), "-t", "30", "-J")
            (ARTIFACTS / f"{label}-iperf-{streams}-{repetition}.json").write_text(result)
            rate = json.loads(result)["end"]["sum_received"]["bits_per_second"]
            rates.append(rate)
            if before:
                after = counters()
                assert after[0][1] > before[0][1] and after[1][2] > before[1][2]
                source_packets = link_from(exec_client, sender_device)[1] - sender[1]
                tx, rx = after[0][1] - before[0][1], after[1][2] - before[1][2]
                print(f"PERF-016 {label} streams={streams} run={repetition} pod_tx_delta={source_packets} "
                      f"overlay_tx_delta={tx} overlay_rx_delta={rx} packet_floor={min(tx, rx) >= source_packets > 0}")
            if exec_server:
                sender_after, receiver_after = endpoint_cgroup(exec_client), endpoint_cgroup(exec_server)
                print(f"PERF-016 {label} streams={streams} run={repetition} "
                      f"sender_throttled_us={sender_after['throttled_usec'] - submitted['throttled_usec']} "
                      f"receiver_throttled_us={receiver_after['throttled_usec'] - received['throttled_usec']}")
        series[streams] = pct(rates, .50)
        print(f"PERF-016 {label} streams={streams} min_bps={min(rates):.0f} "
              f"median_bps={series[streams]:.0f} max_bps={max(rates):.0f}")
    latencies = []
    for repetition in range(5):
        result = exec_client("python3", "/fixture/pingpong.py", ip, "20000")
        (ARTIFACTS / f"{label}-rtt-{repetition}.json").write_text(result)
        samples = json.loads(result)
        assert len(samples) == 20_000
        latencies.append(tuple(pct(samples, q) / 1000 for q in (.50, .99)))
        print(f"PERF-016 {label} run={repetition} p50_us={latencies[-1][0]:.3f} "
              f"p99_us={latencies[-1][1]:.3f}")
    p50, p99 = (pct([run[i] for run in latencies], .50) for i in (0, 1))
    return series, p50, p99


def overlay(fleet):
    rows = setup(fleet, [performance_pod("tx", on="m1"), performance_pod("rx", on="m2")])
    tx, rx = rows["tx"][0], rows["rx"][0]
    assert tx["machine_id"] != rx["machine_id"]
    for command in (("iperf3", "-s"), ("python3", "/fixture/pingpong.py", "serve")):
        run_in(fleet, rx, *command, detached=True)
    for machine in ("m1", "m2"):
        print(f"PERF-016 machine={machine} host_mtu={nic_sample(fleet, machine, 'eth0')[0]} "
              f"overlay_mtu={nic_sample(fleet, machine, 'nca-wg')[0]}")
    port_ready = lambda run: tuple(run("ss", "-ltn").count(f":{port}") for port in (5201, 5202)) == (1, 1)
    wait_for(lambda: port_ready(lambda *args: run_in(fleet, rx, *args)), "overlay probes listening")
    client = lambda *args: run_in(fleet, tx, *args)
    server = lambda *args: run_in(fleet, rx, *args)
    print(f"PERF-016 pod_sender_mtu={link_from(client, 'eth0')[0]} pod_receiver_mtu={link_from(server, 'eth0')[0]}")
    for ident, execute in (("tx", client), ("rx", server)):
        (ARTIFACTS / f"perf016-nca-{ident}-offload.log").write_text(execute("ethtool", "-k", "eth0"))
    prod = measure_transport("overlay", client, rx["ip"],
                             lambda: [nic_sample(fleet, m, "nca-wg") for m in ("m1", "m2")], server)
    host_limits = ("--cpus", ENDPOINT_CPUS, "--memory", ENDPOINT_MEMORY)
    fleet.exec("m1", "docker", "run", "-d", "--network", "host", *host_limits, "--name", "perf-host-client",
               IMAGE, "sleep", "infinity")
    fleet.exec("m2", "docker", "run", "-d", "--network", "host", *host_limits, "--name", "perf-host-server",
               IMAGE, "sh", "-ec", "iperf3 -s & exec python3 /fixture/pingpong.py serve")
    wait_for(lambda: port_ready(lambda *args: fleet.exec(
        "m2", "docker", "exec", "perf-host-server", *args).stdout), "host probes listening")
    host_client = lambda *args: fleet.exec("m1", "docker", "exec", "perf-host-client", *args).stdout
    host_server = lambda *args: fleet.exec("m2", "docker", "exec", "perf-host-server", *args).stdout
    (ARTIFACTS / "perf016-host-tx-offload.log").write_text(host_client("ethtool", "-k", "eth0"))
    (ARTIFACTS / "perf016-host-rx-offload.log").write_text(host_server("ethtool", "-k", "eth0"))
    host = measure_transport("host", host_client, fleet.hosts["m2"], exec_server=host_server)
    sane = (prod[0][1] >= .6 * host[0][1] and prod[0][4] >= .7 * host[0][4]
            and prod[1] <= host[1] + 50 and prod[2] <= host[2] + 150)
    (ARTIFACTS / "perf016-nca-summary.json").write_text(json.dumps({"overlay": prod, "host": host}))
    print(f"PERF-016 host_ratio_single={prod[0][1] / host[0][1]:.4f} "
          f"host_ratio_four={prod[0][4] / host[0][4]:.4f} p50_excess_us={prod[1]-host[1]:.3f} "
          f"p99_excess_us={prod[2]-host[2]:.3f} host_bounds_pass={sane} swarm=pending")


def dns(fleet):
    rows = setup(fleet, [performance_pod("tx", on="m1"), performance_pod("dns", count=3)])
    sender = rows["tx"][0]
    targets = rows["dns"]
    assert len({target["machine_id"] for target in targets}) == 3
    for node in targets:
        endpoint_cgroup(lambda *args: run_in(fleet, node, *args))
    expected = {"dns.netperf.internal": {r["ip"] for r in targets},
                "dns-0.netperf.internal": {next(r["ip"] for r in targets if r["id"].endswith("/0"))}}
    resolver = run_in(fleet, sender, "awk", '$1=="nameserver" { print $2; exit }',
                      "/etc/resolv.conf").strip()
    assert resolver
    results = measure_dns("nca", lambda *args, data=None: run_in(fleet, sender, *args, data=data),
                          resolver, expected)
    (ARTIFACTS / "perf017-nca-summary.json").write_text(json.dumps(results))


def measure_dns(product, execute, resolver, expected):
    results = []
    before = endpoint_cgroup(execute)
    for name, addresses in expected.items():
        def verify():
            answer = execute("dig", "+short", "+tries=1", "+time=1", "@" + resolver, name, "A")
            return addresses == set(answer.split())

        wait_for(verify, f"{name} matches committed Ready addresses")
        for _ in range(100):
            assert verify()
        print(f"PERF-017 product={product} name={name} precondition_samples=100 "
              f"expected_addresses={','.join(sorted(addresses))}", flush=True)
        args = ("dnsperf", "-s", resolver, "-Q", "200", "-t", "1")
        warmup = execute(*args, data=f"{name} A\n" * 2000)
        warm_wall = float(re.search(r"Run time \(s\):\s+([0-9.]+)", warmup)[1])
        assert 9 <= warm_wall <= 12, f"DNS warm-up wall time={warm_wall}"
        result = execute(*args, "-v", data=f"{name} A\n" * 12_000)
        (ARTIFACTS / f"perf017-{product}-{name}.log").write_text(result)
        replies = [line.split() for line in result.splitlines() if line.startswith("> ")]
        latencies = [float(row[-1]) * 1000 for row in replies if row[1] == "NOERROR"]
        def count(statistic):
            return int(re.search(rf"Queries {statistic}:\s+(\d+)", result)[1])

        assert count("sent") == count("completed") == len(replies) == len(latencies) == 12_000
        assert count("lost") == 0
        p50, p99 = (pct(latencies, q) for q in (.50, .99))
        wall = float(re.search(r"Run time \(s\):\s+([0-9.]+)", result)[1])
        assert 59 <= wall <= 62, f"actual DNS measurement wall time={wall}"
        results.append(p99)
        print(f"PERF-017 product={product} name={name} resolver={resolver} n={len(latencies)} p50_ms={p50:.5f} "
              f"p99_ms={p99:.5f} max_ms={max(latencies):.5f} warmup_s={warm_wall:.6f} "
              f"wall_s={wall:.6f} lost=0 non_noerror=0 absolute_pass={p50 <= .5 and p99 <= 2}", flush=True)
    after = endpoint_cgroup(execute)
    print(f"PERF-017 product={product} endpoint_cpus={ENDPOINT_CPUS} endpoint_memory_bytes={ENDPOINT_BYTES} "
          f"query_container_throttled_us={after['throttled_usec'] - before['throttled_usec']}")
    return results


def ingress(fleet):
    members = fleet.members()
    ingress_machines = [m for m, r in members.items() if r["info"]["ingress"]]
    assert len(ingress_machines) == 1
    proxy = ingress_machines[0]
    others = {r["id"] for m, r in members.items() if m != proxy}
    for machine, member in members.items():
        fleet.driver.request("POST", f"/v1/machines/{member['id']}:label",
                             {"labels": {"perf-backend": "yes" if machine != proxy else "no"}})
    web = performance_pod("web", 2, http=True)
    web["placement"] = {"selector": {"labels": {"perf-backend": "yes"}}, "strategy": "spread",
                        "distinct_machines": True}
    backends = setup(fleet, [web], ingress=True)["web"]
    assert {row["machine_id"] for row in backends} == others, (backends, sorted(others))
    location = f"http://{fleet.hosts[proxy]}/"
    host_header = f"Host: {DOMAIN}"

    def request_body():
        reply = docker("exec", CLIENT, "curl", "-fsS", "--max-time", "2", "-H",
                       host_header, location, check=False)
        if reply.returncode == 0 and reply.stdout == "x" * 1024:
            return len(reply.stdout.encode())

    def measure(mode):
        body_bytes = wait_for(request_body, f"{mode} static response")
        print(f"PERF-018 mode={mode} static_body_bytes={body_bytes}", flush=True)
        for row in backends:
            state = endpoint_cgroup(lambda *args: run_in(fleet, row, *args))
            print(f"PERF-018 mode={mode} backend={row['machine_id']} cpu_quota_cores={ENDPOINT_CPUS} "
                  f"memory_bytes={ENDPOINT_BYTES} cpu_stat={state}", flush=True)
        measurements = {}
        for load in ("max", "fixed"):
            argv = ["exec", CLIENT, "oha", "--no-tui", "--output-format", "json", "-c", "64",
                    "-H", host_header, "--wait-ongoing-requests-after-deadline"]
            pace = [] if load == "max" else ["-q", "2000"]
            docker(*argv, *pace, "-z", "10s", location, timeout=20)
            population = ["-z", "30s"] if load == "max" else ["-n", "60000"]
            values = []
            for repetition in range(5):
                before = [int(run_in(fleet, row, "wc", "-l", "/tmp/perf-access").split()[0])
                          for row in backends]
                result = docker(*argv, *pace, *population, location, timeout=40).stdout
                (ARTIFACTS / f"perf018-{mode}-{load}-{repetition}.json").write_text(result)
                report = json.loads(result)
                after = [int(run_in(fleet, row, "wc", "-l", "/tmp/perf-access").split()[0])
                         for row in backends]
                seen = [b - a for a, b in zip(before, after)]
                requested = sum(report["statusCodeDistribution"].values())
                assert report["statusCodeDistribution"] == {"200": requested}
                assert requested > 0 and not report["errorDistribution"]
                assert report["summary"]["totalData"] == body_bytes * requested
                if load == "fixed":
                    assert requested == 60000
                    assert 29.5 <= report["summary"]["total"] <= 31.0, report["summary"]
                assert requested <= sum(seen) <= requested + 128
                assert min(seen) >= .4 * sum(seen)
                rps = report["summary"]["requestsPerSec"]
                p99 = report["latencyPercentiles"]["p99"] * 1000
                values.append((rps, p99))
                print(f"PERF-018 mode={mode} load={load} run={repetition} requests={requested} "
                      f"backend_counts={seen} rps={rps:.2f} p99_ms={p99:.4f}", flush=True)
            rates, latencies = zip(*values)
            rate, latency = pct(rates, .50), pct(latencies, .50)
            print(f"PERF-018 mode={mode} load={load} n={len(values)} "
                  f"min_rps={min(rates):.2f} median_rps={rate:.2f} max_rps={max(rates):.2f} "
                  f"min_p99_ms={min(latencies):.4f} median_p99_ms={latency:.4f} max_p99_ms={max(latencies):.4f}",
                  flush=True)
            measurements[load] = rate, latency
        return measurements

    prod = measure("daemon")
    for machine in fleet.hosts:
        fleet.exec(machine, "systemctl", "stop", "nca.service")
    fleet.exec(proxy, "docker", "rm", "-f", "nca-caddy", check=False)
    caddyfile = "\n".join(("{", "admin off", "auto_https off", "}", f"http://{DOMAIN} {{",
                       "reverse_proxy " + " ".join(f"{r['ip']}:8080" for r in backends) + " {",
                       "lb_policy round_robin", "}", "}"))
    fleet.exec(proxy, "tee", "/tmp/Caddyfile.perf", data=caddyfile)
    fleet.exec(proxy, "docker", "run", "-d", "--network", "host", "--name", "perf-caddy",
               "-v", "/tmp/Caddyfile.perf:/etc/caddy/Caddyfile:ro", os.environ["CADDY_IMAGE"])
    baseline = measure("standalone")
    throughput, latency = prod["max"][0], prod["fixed"][1]
    ratio, inflation = throughput / baseline["max"][0], latency / baseline["fixed"][1]
    absolute_pass = throughput >= 5000 and latency <= 10
    relative_pass = ratio >= .95 and inflation <= 1.1
    print(f"PERF-018 rps={throughput:.2f} p99_ms={latency:.4f} ratio={ratio:.5f} "
          f"inflation={inflation:.5f} absolute_pass={absolute_pass} relative_pass={relative_pass}", flush=True)
    assert absolute_pass and relative_pass, "PERF-018 ingress latency or throughput gate missed"


def autoscale(fleet):
    results = []
    with (ARTIFACTS / "perf023-cpu.csv").open("w") as file, ThreadPoolExecutor(max_workers=2) as pool:
        table = csv.writer(file)
        table.writerow(("repeat", "elapsed_s", "replica0_mcpu", "replica1_mcpu", "phase"))
        for repetition in range(6):
            workload = pod("web", 2)
            workload.update(command=["python3", "/fixture/cpu-step.py"],
                            resources={"cpu": .2, "memory": "32Mi"},
                            autoscaling={"min_replicas": 2, "max_replicas": 6,
                                         "metrics": [{"type": "cpu", "target": .5}]})
            original = setup(fleet, [workload], distinct=False)["web"]
            original_ids = {row["id"] for row in original}
            cgroups = []
            for row in original:
                machine = fleet.machine_names[row["machine_id"]]
                [cid] = fleet.exec(machine, "docker", "ps", "--no-trunc", "-q", "--filter",
                                   f"label=nca.alloc={row['id']}").stdout.split()
                pid = int(fleet.exec(machine, "docker", "inspect", "--format", "{{.State.Pid}}", cid).stdout)
                group = fleet.exec(machine, "cat", f"/proc/{pid}/cgroup").stdout.strip().split("0::", 1)[1]
                assert group.startswith("/") and cid in group
                cgroups.append((machine, f"/sys/fs/cgroup{group}/cpu.stat"))

            def sample(scope):
                machine, path = scope
                stats = dict(line.split() for line in fleet.exec(machine, "cat", path).stdout.splitlines())
                return time.monotonic(), int(stats["usage_usec"])

            start = time.monotonic()
            previous = list(pool.map(sample, cgroups))
            triggered = False
            reached = None
            added = None
            for second in range(1, 125):
                time.sleep(max(0, start + second - time.monotonic()))
                current = list(pool.map(sample, cgroups))
                millicores = [(cpu - old_cpu) / (at - old_at) / 1000
                              for (at, cpu), (old_at, old_cpu) in zip(current, previous)]
                previous = current
                observed = max(at for at, _ in current)
                table.writerow((repetition, observed - start, *millicores, "high" if triggered else "low"))
                if not triggered:
                    assert max(millicores) < 100, f"warm-up above target: {millicores}"
                    if second == 60:
                        assert len(fleet.driver.instances(APP)) == 2
                        list(pool.map(lambda row: run_in(fleet, row, "touch", "/tmp/perf-load"), original))
                        triggered = True
                    continue
                if reached is None and sum(millicores) / 2 > 100:
                    reached = observed
                while True:
                    try:
                        item = fleet.driver.events.get_nowait()
                    except queue.Empty:
                        break
                    if isinstance(item, Exception):
                        raise item
                    when, event = item
                    identity = (event.get("data") or {}).get("instance", "")
                    if when >= start and identity.startswith(f"{APP}/web/") and identity not in original_ids:
                        added = when
                        break
                if added is not None and reached is not None:
                    break
            file.flush()
            assert reached is not None and added is not None, (reached, added)
            elapsed = max(0, added - reached)
            if repetition:
                results.append(elapsed)
            print(f"PERF-023 run={repetition} crossing_s={reached-start:.6f} "
                  f"first_added_ready_s={elapsed:.6f}", flush=True)
            fleet.driver.delete(APP)

            def removed():
                return all(not any(row.startswith(f"{APP}/web/") for row in fleet.exec(
                    m, "docker", "ps", "-a", "--filter", "label=nca.alloc",
                    "--format", '{{.Label "nca.alloc"}}').stdout.splitlines()) for m in fleet.hosts)
            wait_for(removed, "previous autoscaling workload removed")
    assert len(results) == 5
    print(f"PERF-023 n=5 min_s={min(results):.5f} median_s={pct(results, .5):.5f} max_s={max(results):.5f} "
          f"absolute_pass={pct(results, .5) <= 25 and max(results) <= 40}")


def main():
    mode, ca, *hosts = sys.argv[1:]
    fleet = Fleet(ca, hosts, "pod.ready" if mode == "autoscale" else None)
    try:
        wait_for(fleet.all_ready, "three Ready network fixture machines")
        {"overlay": overlay, "dns": dns, "ingress": ingress, "autoscale": autoscale}[mode](fleet)
    finally:
        fleet.driver.close()


if __name__ == "__main__":
    main()
