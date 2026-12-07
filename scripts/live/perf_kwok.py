"""Bind the exact seeded PERF-013 population to KWOK nodes with the same capacity."""

import collections
import json
import math
import queue
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_kube_workloads import DEPLOYMENTS, Kube
from perf_workloads import wait_for


MASK = 2**64 - 1
PHI = 0x9E3779B97F4A7C15


def choices(seed):
    value = seed ^ PHI
    while True:
        value = (value + PHI) & MASK
        z = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
        yield (z ^ (z >> 31)) % 6


def kubectl(*args, data=None):
    return docker("exec", "-i", Fleet.container("m1"), "k3s", "kubectl", "--request-timeout=110s",
                  *args, data=data).stdout


def add_nodes(cpus, memory):
    nodes = []
    for i in range(100):
        name = f"perf-node-{i:03}"
        capacity = {"cpu": f"{cpus}m", "memory": str(memory), "pods": "2500"}
        nodes.append({"apiVersion": "v1", "kind": "Node", "metadata": {"name": name,
            "annotations": {"kwok.x-k8s.io/node": "fake", "node.alpha.kubernetes.io/ttl": "0"},
            "labels": {"type": "kwok-perf", "kubernetes.io/hostname": name,
                       "kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"}},
            "spec": {"taints": [{"key": "kwok.x-k8s.io/node", "value": "fake", "effect": "NoSchedule"}]},
            "status": {"capacity": capacity, "allocatable": capacity,
                "nodeInfo": {"architecture": "amd64", "operatingSystem": "linux", "kubeletVersion": "fake"}}})
    kubectl("create", "-f", "-", data=json.dumps({"apiVersion": "v1", "kind": "List", "items": nodes}))

    def ready():
        found = json.loads(kubectl("get", "nodes", "-l", "type=kwok-perf", "-o", "json"))["items"]
        return len(found) == 100 and all(any(c["type"] == "Ready" and c["status"] == "True"
            for c in node.get("status", {}).get("conditions", [])) for node in found)

    wait_for(ready, "100 KWOK nodes Ready", timeout=120)


def workloads(seed, node_cpus):
    rng = choices(seed)
    terms = []
    for app in range(10):
        for pod in range(5):
            name = f"placement-{seed}-a{app}-p{pod}"
            group = f"placement-{seed}-a{app}"
            iso = "app" if app == 0 else "pod" if app == 1 else "shared"
            labels = {"fixture": "perf", "target": str(seed), "application": group, "group": name,
                      "isolation": iso}
            cpu = math.floor(node_cpus / 40_000 * (.75 + .05 * next(rng)) * 1000 + .5)
            spec = {"nodeSelector": {"type": "kwok-perf"}, "tolerations": [
                    {"key": "kwok.x-k8s.io/node", "operator": "Equal", "value": "fake", "effect": "NoSchedule"}],
                    "containers": [{"name": "fixture", "image": "fixture/small:1",
                        "resources": {"requests": {"cpu": f"{cpu}m", "memory": "4Mi"}}}]}
            if iso != "shared":
                field, value = ("application", group) if iso == "app" else ("group", name)
                spec["affinity"] = {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
                    {"labelSelector": {"matchExpressions": [{"key": field, "operator": "NotIn", "values": [value]}]},
                     "topologyKey": "kubernetes.io/hostname"}]}}
            terms.append({"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name,
                "labels": labels}, "spec": {"replicas": 50, "selector": {"matchLabels": labels},
                "template": {"metadata": {"labels": labels}, "spec": spec}}})
    return terms


def verify(rows, cpus, memory):
    assert len(rows) == 2500 and all(pod["status"]["phase"] != "Pending" for pod in rows)
    hosts = collections.defaultdict(list)
    for pod in rows:
        node = pod["spec"]["nodeName"]
        assert node.startswith("perf-node-")
        hosts[node].append(pod)
    for pods in hosts.values():
        assert sum(int(p["spec"]["containers"][0]["resources"]["requests"]["cpu"].removesuffix("m"))
                   for p in pods) <= cpus
        assert len(pods) * 4 * 1024**2 <= memory
        apps = {p["metadata"]["labels"]["application"] for p in pods}
        groups = {p["metadata"]["labels"]["group"] for p in pods}
        for pod in pods:
            labels = pod["metadata"]["labels"]
            assert labels["isolation"] != "app" or len(apps) == 1
            assert labels["isolation"] != "pod" or len(groups) == 1
    assert sorted(Counter(row["metadata"]["labels"]["group"] for row in rows).values()) == [50] * 50


def main(host, cert_dir, nca_log):
    text = Path(nca_log).read_text()
    cpu, memory = map(int, re.search(r"PERF-013 worker_cpu_milli=(\d+) worker_memory_bytes=(\d+)", text).groups())
    add_nodes(cpu, memory)
    samples = []
    kube = Kube(host, Path(cert_dir))
    for i, seed in enumerate(range(240130, 240136)):
        data = json.dumps({"kind": "List", "apiVersion": "v1", "items": workloads(seed, cpu)})
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            submit = pool.submit(kubectl, "create", "-f", "-", data=data)
            seen = {}
            while len(seen) < 2500:
                sample = kube.events.get(timeout=60)
                if isinstance(sample, Exception):
                    raise sample
                pod = sample.pod
                meta = pod["metadata"]
                if meta["labels"].get("target") == str(seed) and pod["spec"].get("nodeName"):
                    seen.setdefault(meta["uid"], sample.seen)
            submit.result()
        latest = max(seen.values())
        final = wait_for(lambda: pods if len(pods := kube.current(str(seed))) == 2500 and
                         all(p.get("status", {}).get("phase") == "Running" for p in pods) else None,
                         "2500 bound and Running on KWOK", timeout=120)
        verify(final, cpu, memory)
        assert {p["metadata"]["uid"] for p in final} == seen.keys()
        rate = 2500 / (latest - started)
        print(f"PERF-013 product=k3s-kwok run={i} seed={seed} bound=2500 elapsed_s={latest-started:.6f} "
              f"placements_s={rate:.4f}", flush=True)
        if i:
            samples.append(rate)
        kubectl("delete", "deployment", "-l", f"target={seed}", "--cascade=foreground", "--timeout=120s")
        wait_for(lambda: not kube.current(str(seed)), "all previous KWOK fixture Pods removed")
    native = float(re.search(r"PERF-013 n=5 min_floor=[\d.]+ median_floor=([\d.]+)",text)[1])
    median = pct(samples,.50)
    print(f"PERF-013 product=k3s-kwok n=5 min={min(samples):.4f} median={median:.4f} max={max(samples):.4f} "
          f"nca_over_k3s={native/median:.6f} minimum_ratio=1.5", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])