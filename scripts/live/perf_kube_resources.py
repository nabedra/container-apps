"""Measure intentional k3s process boundaries alongside live nca resource cases."""

import csv
import http.client
import json
import os
import ssl
import sys
import time
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_workloads import wait_for


SAMPLE = r'''
server_pid=$1; shift
printf 'main %s\n' "$server_pid"
awk '/^VmRSS:/ { print $2 }' "/proc/$server_pid/status"
sed 's/^[^)]*) //' "/proc/$server_pid/stat" | awk '{print $12 + $13, $20}'
for group; do
   dir="/sys/fs/cgroup$group"
   test -r "$dir/cgroup.procs"
   find "$dir" -name cgroup.procs -exec cat {} + | sort -un |
   while read -r pid; do
       awk '/^VmRSS:/ { print $2 }' "/proc/$pid/status" 2>/dev/null || true
   done | awk '{sum += $1; seen++} END {if (!seen) exit 1; print sum}'
   awk '$1 == "usage_usec" {print $2}' "$dir/cpu.stat"
done
'''


def machine(machine_name, *args):
    return docker("exec", "-i", Fleet.container(machine_name), *args).stdout


def kube(*args, machine_name="m1"):
    return machine(machine_name, "k3s", "kubectl", "--request-timeout=8s", *args)


def get_object(*args):
    return json.loads(kube("get", *args, "-o", "json"))


def etcd_metric(machine_name):
    dump = machine(machine_name, "curl", "--fail", "--silent", "--max-time", "3",
                   "http://127.0.0.1:2381/metrics")
    keys = {"etcd_server_is_leader", "etcd_server_leader_changes_seen_total"}
    found = {line.split()[0]: float(line.split()[1]) for line in dump.splitlines()
             if line and line.split()[0] in keys}
    assert found.keys() == keys, found
    return found["etcd_server_is_leader"], found["etcd_server_leader_changes_seen_total"]


def preload_writes(host, certs):
    context = ssl.create_default_context(cafile=certs / "certificate-authority.pem")
    context.load_cert_chain(certs / "client-certificate.pem", certs / "client-key.pem")
    connection = http.client.HTTPSConnection(host, 6443, context=context, timeout=20)
    collection = "/api/v1/namespaces/default/configmaps"
    previous = 0
    try:
        for value in range(1_000):
            if value == 0:
                request = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "resource-marker"},
                           "data": {"fixture": str(value)}}
                method, endpoint, content = "POST", collection, "application/json"
            else:
                request = {"data": {"fixture": str(value)}}
                method, endpoint, content = "PATCH", collection + "/resource-marker", "application/merge-patch+json"
            connection.request(method, endpoint, json.dumps(request), {"Content-Type": content})
            response = connection.getresponse()
            row = json.loads(response.read())
            assert 200 <= response.status < 300 and row["data"]["fixture"] == str(value)
            observed = int(row["metadata"]["resourceVersion"])
            assert observed > previous, observed
            previous = observed
    finally:
        connection.close()


def workload(target, image):
    labels = {"fixture": "perf-resources"}
    resource = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "perf-resources"},
                "spec": {"replicas": 10, "selector": {"matchLabels": labels},
                         "template": {"metadata": {"labels": labels}, "spec": {
                             "nodeSelector": {"kubernetes.io/hostname": target},
                             "containers": [{"name": "web", "image": image, "imagePullPolicy": "IfNotPresent",
                                             "command": ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"],
                                             "resources": {"requests": {"cpu": "50m", "memory": "32Mi"}}}]}}}}
    docker("exec", "-i", Fleet.container("m1"), "k3s", "kubectl", "create", "-f", "-", data=json.dumps(resource))
    wait_for(lambda: ready_workloads(target), "ten Ready k3s workload containers", timeout=120)


def ready_workloads(target):
    rows = get_object("pods", "-l", "fixture=perf-resources")["items"]
    if len(rows) == 10 and all(row["spec"].get("nodeName") == target and
                               any(c["type"] == "Ready" and c["status"] == "True"
                                   for c in row.get("status", {}).get("conditions", [])) for row in rows):
        return sorted(row["metadata"]["uid"] for row in rows)
    return None


def process_identity(target):
    server_pid = int(machine(target, "systemctl", "show", "-p", "MainPID", "--value", "k3s-perf.service"))
    assert server_pid > 1
    groups = {}
    rows = get_object("pods", "-n", "kube-system", "--field-selector", f"spec.nodeName={target}")["items"]
    for row in rows:
        name = row["metadata"]["name"]
        if row.get("status", {}).get("phase") != "Running" or name.startswith(("traefik-", "svclb-traefik-")):
            continue
        for status in row["status"].get("containerStatuses", []):
            if "running" not in status.get("state", {}):
                continue
            runtime, cid = status["containerID"].split("://")
            assert runtime == "containerd" and cid
            inspected = json.loads(machine(target, "k3s", "crictl", "inspect", cid))
            pid = inspected["info"]["pid"]
            cg = machine(target, "cat", f"/proc/{pid}/cgroup").strip().split("0::", 1)[1]
            assert cg.startswith("/") and cid in cg
            groups[(name, status["name"])] = (pid, cg)
    return server_pid, groups


def process_sample(target, identity, hz):
    pid, addons = identity
    groups = [cg for _, cg in addons.values()]
    result = machine(target, "sh", "-eu", "-c", SAMPLE, "sh", str(pid), *groups).splitlines()
    assert len(result) == 3 + 2 * len(groups) and result[0] == f"main {pid}", result
    ticks, pid_start = map(int, result[2].split())
    addons = list(map(int, result[3:]))
    return int(result[1]) + sum(addons[::2]), ticks * 1_000_000 / hz + sum(addons[1::2]), pid_start


def measure(mode, hosts, certs):
    leader_case = mode == "resources-leader"
    record = "PERF-003" if leader_case else "PERF-002"
    nodes = [f"m{i + 1}" for i in range(len(hosts))]
    if leader_case:
        leaders = [i for i, machine_name in enumerate(nodes) if etcd_metric(machine_name)[0] == 1]
        assert len(leaders) == 1, leaders
        target = nodes[leaders[0]]
        preload_writes(hosts[leaders[0]], certs)
    else:
        target = "m4"
        assert "node-role.kubernetes.io/control-plane" not in get_object("node", target)["metadata"]["labels"]
    workload(target, os.environ["NCA_PERF_RESOURCE_IMAGE"])
    time.sleep(120)
    before = ready_workloads(target)
    assert before
    identity = process_identity(target)
    prior_etcd = etcd_metric(target) if leader_case else None
    if prior_etcd is not None:
        assert prior_etcd[0] == 1
    groups = sorted(f"{name}/{container}" for name, container in identity[1])
    print(f"{record} product=k3s target={target} addons={groups} nodes={len(nodes)}", flush=True)
    hz = int(machine(target, "getconf", "CLK_TCK"))
    series = []
    pid_start = None
    start = time.monotonic()
    with (Path(os.environ["PERF_ARTIFACTS"]) / f"{record.lower()}-k3s.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("tick", "elapsed_s", "rss_kib", "cpu_usage_usec"))
        for tick in range(301):
            time.sleep(max(0, start + tick - time.monotonic()))
            rss, usage, observed = process_sample(target, identity, hz)
            if pid_start is not None:
                assert observed == pid_start
            pid_start = observed
            sample = (time.monotonic() - start, rss, usage)
            series.append(sample)
            writer.writerow((tick, *sample))
    assert ready_workloads(target) == before
    assert process_identity(target) == identity
    if prior_etcd is not None:
        assert etcd_metric(target) == prior_etcd, "etcd leadership changed during the sample"
    cpu = (series[-1][2] - series[0][2]) / ((series[-1][0] - series[0][0]) * 10_000)
    rss = pct([sample[1] for sample in series[1:]], .95)
    print(f"{record} product=k3s rss_p95_kib={rss} cpu_pct={cpu:.5f} samples=300", flush=True)
    return rss, cpu


def compare(mode, nca_log, remote):
    record = "PERF-003" if mode == "resources-leader" else "PERF-002"
    summary = next(line for line in Path(nca_log).read_text().splitlines() if line.startswith(record + " nodes="))
    fields = dict(field.split("=", 1) for field in summary.split()[1:])
    rss, cpu = float(fields["rss_p95_kib"]) / remote[0], float(fields["cpu_pct"]) / remote[1]
    limit = .25 if record == "PERF-003" else .4
    print(f"{record} nca_nodes={fields['nodes']} nca_role={fields['role']} rss_ratio={rss:.5f} "
          f"cpu_ratio={cpu:.5f} rss_limit={limit} cpu_limit=0.5 comparisons_pass={rss <= limit and cpu <= .5}",
          flush=True)


if __name__ == "__main__":
    mode, directory, nca_log, *hosts = sys.argv[1:]
    compare(mode, nca_log, measure(mode, hosts, Path(directory)))