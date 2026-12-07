"""Measure bundled metrics-server/HPA from host cgroup counters to Pod Ready."""

import csv
import json
import os
import queue
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_kube_workloads import DEPLOYMENTS, Kube
from perf_workloads import wait_for


AUTOSCALERS = "/apis/autoscaling/v2/namespaces/default/horizontalpodautoscalers"


def pod_ready(row):
    return any(c["type"] == "Ready" and c["status"] == "True"
               for c in row.get("status", {}).get("conditions", []))


def machine_exec(machine, *args):
    return docker("exec", "-i", Fleet.container(machine), *args).stdout


def pod_scope(row):
    [status] = row["status"]["containerStatuses"]
    name = row["metadata"]["name"]
    machine = row["spec"]["nodeName"]
    cid = status["containerID"].split("://", 1)[1]
    runtime = json.loads(machine_exec(machine, "k3s", "crictl", "inspect", cid))
    pid = runtime["info"]["pid"]
    group = machine_exec(machine, "cat", f"/proc/{pid}/cgroup").strip().split("0::", 1)[1]
    assert group.startswith("/") and cid in group
    return machine, name, f"/sys/fs/cgroup{group}/cpu.stat"


def sample(scope):
    machine, _, path = scope
    fields = dict(line.split() for line in machine_exec(machine, "cat", path).splitlines())
    return time.monotonic(), int(fields["usage_usec"])


def increase_load(scope):
    # The server provides kubectl's cluster configuration. A Pod's agent only supplies
    # its local cgroup counters.
    try:
        machine_exec("m1", "k3s", "kubectl", "exec", scope[1], "--", "touch", "/tmp/perf-load")
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"CPU step failed for {scope[1]}: {error.stderr.strip()}") from error


def apply(kube, name, image):
    labels = {"fixture": "perf", "target": name}
    container = {"name": "cpu", "image": image, "imagePullPolicy": "Never",
                 "command": ["python3", "/fixture/cpu-step.py"],
                 "resources": {"requests": {"cpu": "200m", "memory": "32Mi"},
                               "limits": {"cpu": "200m", "memory": "32Mi"}}}
    pod = {"metadata": {"labels": labels}, "spec": {"containers": [container]}}
    kube.request("POST", DEPLOYMENTS, {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name},
                "spec": {"replicas": 2, "selector": {"matchLabels": labels}, "template": pod}})
    kube.request("POST", AUTOSCALERS, {"apiVersion": "autoscaling/v2", "kind": "HorizontalPodAutoscaler",
                 "metadata": {"name": name}, "spec": {"scaleTargetRef": {"apiVersion": "apps/v1",
                     "kind": "Deployment", "name": name}, "minReplicas": 2, "maxReplicas": 6,
                     "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {
                         "type": "Utilization", "averageUtilization": 50}}}]}})


def measure(kube, name, identity, table, i, pool):
    scopes = [pod_scope(row) for row in identity]
    original = {row["metadata"]["uid"] for row in identity}
    previous = list(pool.map(sample, scopes))
    start = time.monotonic()
    crossing = None
    high = False
    added = None
    for step in range(1, 150):
        time.sleep(max(0, start + step - time.monotonic()))
        current = list(pool.map(sample, scopes))
        values = [(usage - old) / (at - old_at) / 1000 for (at, usage), (old_at, old) in zip(current, previous)]
        previous = current
        now = max(at for at, _ in current)
        table.writerow((i, now - start, *values, "high" if high else "low"))
        if not high:
            assert max(values) < 100
            if step == 60:
                rows = kube.current(name)
                assert len(rows) == 2 and all(pod_ready(r) for r in rows)
                progress = kube.request("GET", AUTOSCALERS + "/" + name)["status"]
                assert progress["currentReplicas"] == 2 and progress["desiredReplicas"] == 2
                assert any(c["type"] == "ScalingActive" and c["status"] == "True"
                           for c in progress["conditions"])
                list(pool.map(increase_load, scopes))
                high = True
            continue
        if crossing is None and sum(values) / len(values) > 100:
            crossing = now
        while True:
            try:
                event = kube.events.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, Exception):
                raise event
            meta = event.pod["metadata"]
            if meta["labels"].get("target") == name and meta["uid"] not in original and pod_ready(event.pod):
                added = event.seen if added is None else min(added, event.seen)
        if crossing is not None and added is not None:
            assert added >= crossing
            return crossing - start, added - crossing
    raise RuntimeError("no added HPA pod became Ready inside the measurement window")


def main(host, certs, image):
    kube = Kube(host, Path(certs))
    samples = []
    path = Path(os.environ["PERF_ARTIFACTS"]) / "perf023-k3s.csv"
    with path.open("w", newline="") as file, ThreadPoolExecutor(max_workers=2) as pool:
        writer = csv.writer(file)
        writer.writerow(("repeat", "elapsed_s", "replica0_mcpu", "replica1_mcpu", "phase"))
        for i in range(6):
            name = f"perf-hpa-{i}"
            apply(kube, name, image)

            def originals():
                rows = kube.current(name)
                return rows if len(rows) == 2 and all(pod_ready(r) for r in rows) else None

            rows = wait_for(originals, "two HPA workload pods Ready", timeout=100)
            crossing, elapsed = measure(kube, name, rows, writer, i, pool)
            file.flush()
            print(f"PERF-023 product=k3s run={i} crossing_s={crossing:.6f} first_added_ready_s={elapsed:.6f}",
                  flush=True)
            if i:
                samples.append(elapsed)
            kube.request("DELETE", AUTOSCALERS + "/" + name)
            kube.delete(name)
    assert len(samples) == 5
    print(f"PERF-023 product=k3s n=5 min_s={min(samples):.6f} median_s={pct(samples, .50):.6f} "
          f"max_s={max(samples):.6f}", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
